"""Backup CLI preserves approved sentences and never prints exception content."""
from contextlib import ExitStack, contextmanager, redirect_stdout, redirect_stderr
import argparse
import io
import json
import os
import runpy
import shlex
import subprocess
from pathlib import Path
import unittest
from unittest.mock import patch

from duplum import __main__ as command
from duplum import backup
from duplum.cli import storage_backup, backup_wording as wording

NAME = '20261230T081500Z-manual-3f9a0c12'
STATE = os.path.normpath('/fictional-state')


def expected_list_command(to=None):
    words = ['duplum', 'storage', 'backup', '--state-dir', STATE, '--list']
    if to is not None:
        words.extend(['--to', to])
    return subprocess.list2cmdline(words) if os.name == 'nt' else shlex.join(words)


@contextmanager
def no_argparse_objects():
    parser_type, formatter_type = argparse.ArgumentParser, argparse.HelpFormatter
    with ExitStack() as stack:
        # Patch original constructors too: previously imported subclasses must not evade the guard.
        stack.enter_context(patch.object(parser_type, '__init__', side_effect=AssertionError('Backup constructed ArgumentParser')))
        stack.enter_context(patch.object(formatter_type, '__init__', side_effect=AssertionError('Backup constructed HelpFormatter')))
        stack.enter_context(patch.object(argparse, 'ArgumentParser', side_effect=AssertionError('Backup called ArgumentParser')))
        stack.enter_context(patch.object(argparse, 'HelpFormatter', side_effect=AssertionError('Backup called HelpFormatter')))
        yield


class BackupCliTests(unittest.TestCase):
    def invoke(self, arguments=(), **patches):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            from contextlib import ExitStack
            with ExitStack() as stack:
                for name, value in patches.items():
                    stack.enter_context(patch.object(backup, name, value, create=True))
                rc = command.main(['storage', 'backup', '--state-dir', STATE] + list(arguments))
        return rc, out.getvalue(), err.getvalue()

    def test_wording_golden(self):
        self.assertEqual(wording.I1, 'A backup of your records was made. It includes the files you sent to agents. It is in:')
        self.assertEqual(wording.I2, 'A backup of your records was made before the move. It includes the files you sent to agents, and it stays until you remove it. It is in:')
        self.assertEqual(wording.I3, "There isn't room for the backup, so nothing was changed.")
        self.assertEqual(wording.I7['Motet'], 'Motet did not close cleanly last time, so no backup was made. Open Motet once, close it, then run this again.')
        self.assertEqual(wording.I7['Duplum'], 'Duplum did not close cleanly last time, so no backup was made. Start Duplum once, stop it, then run this again.')
        self.assertEqual(wording.I8, 'The backup could not be checked against your records, so it was not kept. Nothing was changed.')
        self.assertEqual(wording.I10, 'An unfinished backup from last time was cleared.')
        self.assertEqual(wording.I11, 'Backup stopped. Nothing was kept, and nothing was changed.')
        self.assertEqual(wording.I12, 'An older backup was removed: {name}. Duplum keeps your three newest.')
        self.assertEqual(wording.I13, 'Backup removed: {name}.')
        self.assertEqual(wording.I14, 'This is your only backup, so it was not removed.')
        self.assertEqual(wording.I15, 'This is the backup from before the last move, so it was not removed.')

    def test_review_wording_golden(self):
        approved = {
            'I16D': 'That folder is inside the records being backed up, so no backup was made.',
            'I16E': 'The folder above that one does not exist, so no backup was made.',
            'I16F': "That path goes through a link to another folder, so no backup was made. Give the folder's own path.",
            'I16G': 'That folder is already a backup made by Duplum, so no backup was made.',
            'I16H': 'That folder is inside a backup made by Duplum, so no backup was made.',
            'I17': 'There is a stray file among the files you sent to agents, so no backup was made. Move it out, then run this again:',
            'I17_MANY': 'There are stray files among the files you sent to agents, so no backup was made. Move them out, then run this again:',
            'I18': 'Another backup command is still running, so nothing was changed. Run this again when it has finished.',
            'I19_ONE': 'You have one backup:', 'I19_MANY': 'Your backups, newest first:',
            'I19_LOCATION_ONE': 'It is in:', 'I19_LOCATION_MANY': 'They are in:',
            'I19B': 'There are no backups in:',
            'I30': 'A backup was made, but Duplum could not confirm it was saved. Your records were not changed. Check with:',
            'I31': 'Removing that backup did not finish. To see what is left:',
            'I32': 'That backup is damaged, so Duplum left it alone. You can delete its folder yourself:',
            'I33': 'Make a backup of your records and the files you sent to agents.',
            'I33_TO': 'Put the backup in this folder instead of the usual one.',
            'I33_LIST': 'Show your backups.', 'I33_REMOVE': 'Remove one backup, by the name --list shows.',
            'I33_JSON': 'Print the result for a program to read.', 'I33_STATE': 'The folder where your records are kept.',
        }
        for key, sentence in approved.items():
            with self.subTest(key=key):
                self.assertEqual(getattr(wording, key), sentence)

    def test_done_only_after_make_returns(self):
        def make(state, **kwargs):
            self.assertEqual(state, STATE)
            self.assertIsNone(kwargs['to'])
            return os.path.join(STATE, 'backups', NAME)
        rc, out, err = self.invoke(make_backup=make)
        self.assertEqual((rc, out, err), (0, wording.I1 + '\n' + os.path.join(STATE, 'backups', NAME) + '\n', ''))

    def test_json_done_is_machine_only(self):
        rc, out, err = self.invoke(['--json'], make_backup=lambda *a, **k: '/fictional-copy')
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {'backup': '/fictional-copy', 'events': []})
        self.assertEqual(err, '')

    def test_pruning_is_reported_after_the_new_backup(self):
        def make(*args, **kwargs):
            kwargs['on_event']('cleared_partial', {'name': NAME + '.partial'})
            kwargs['on_event']('removed_backup', {'name': NAME})
            return '/fictional-copy'
        rc, out, err = self.invoke(make_backup=make)
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines(), [wording.I10, wording.I1, '/fictional-copy', wording.I12.format(name=NAME)])
        self.assertEqual(err, '')

    def test_remove_and_list_use_custom_folder(self):
        calls = []
        def remove(folder, name, *, state_dir):
            calls.append((folder, name, state_dir)); return True
        rc, out, err = self.invoke(['--to', '/fictional-copies', '--remove', NAME], remove_backup=remove)
        self.assertEqual((rc, out, err), (0, wording.I13.format(name=NAME) + '\n', ''))
        self.assertEqual(calls, [('/fictional-copies', NAME, STATE)])
        rc, out, err = self.invoke(['--to', '/fictional-copies', '--list', '--json'], list_backups=lambda p: [{'name': NAME}])
        self.assertEqual((rc, json.loads(out), err), (0, {'backups': [{'name': NAME}]}, ''))

    def test_empty_list_remains_machine_data(self):
        rc, out, err = self.invoke(['--list', '--json'], list_backups=lambda p: [])
        self.assertEqual((rc, json.loads(out), err), (0, {'backups': []}, ''))

    def test_each_refusal_has_exact_approved_lines(self):
        cases = [
            ('running', {'running': ('Motet',)}, [wording.I5[('Motet',)]]),
            ('running', {'running': ('Duplum',)}, [wording.I5[('Duplum',)]]),
            ('running', {'running': ('Duplum','Motet')}, [wording.I5[('Motet','Duplum')]]),
            ('journal', {'program': 'Motet'}, [wording.I7['Motet']]),
            ('journal', {'program': 'Duplum'}, [wording.I7['Duplum']]),
            ('space', {'needed': 1234, 'free': 2}, [wording.I3, 'It needs about 1 MB. Less than 1 MB is free.']),
            ('missing', {}, [wording.E14, wording.I9]),
            ('origin', {}, [wording.E15, wording.I9]),
            ('marker', {}, [wording.E15, wording.I9]),
            ('reader', {}, [wording.E31, wording.I9]),
            ('only_backup', {}, [wording.I14]),
            ('newest_pre_move', {}, [wording.I15]),

            ('private', {}, [wording.I16['private']]),
            ('local_disk', {}, [wording.I16['local_disk']]),
            ('changed', {}, [wording.I8]),
            ('verification', {}, [wording.I8]),
        ]
        for kind, details, expected in cases:
            with self.subTest(kind=kind, details=details):
                def fail(*a, **k):
                    raise backup.BackupError(kind, **details)
                rc, out, err = self.invoke(make_backup=fail)
                self.assertEqual((rc, out, err.splitlines()), (1, '', expected))

    def test_remove_io_failure_and_interrupt_use_the_remove_sentence(self):
        for failure in (OSError('fictional-private-content'), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                def fail(*a, **k):
                    raise failure
                rc, out, err = self.invoke(['--remove', NAME, '--to', '/fictional copies'], remove_backup=fail)
                self.assertEqual((rc, out, err.splitlines()), (1, '', [wording.I31, expected_list_command('/fictional copies')]))
                self.assertNotIn('fictional-private-content', err)

    def test_exception_details_are_not_public(self):
        def fail(*a, **k):
            raise OSError('fictional-private-record-contents')
        rc, out, err = self.invoke(make_backup=fail)
        self.assertEqual((rc, out, err), (1, '', wording.I8 + '\n'))
        rc, out, err = self.invoke(['--json'], make_backup=fail)
        self.assertEqual((rc, out, json.loads(err)), (1, '', {'error': 'verification', 'events': []}))

    def test_json_space_reports_only_fixed_numeric_details(self):
        def fail(*a, **k):
            raise backup.BackupError('space', needed=4000, free=2000, hidden='fictional-private-content')
        rc, out, err = self.invoke(['--json'], make_backup=fail)
        self.assertEqual((rc, out), (1, ''))
        self.assertEqual(json.loads(err), {'error': 'space', 'details': {'needed': 4000, 'free': 2000}, 'events': []})

    def test_uncertain_publication_names_the_check_command(self):
        def fail(*a, **k):
            raise backup.BackupError('published_unconfirmed', folder='/fictional-copy')
        rc, out, err = self.invoke(['--to', '/fictional copies'], make_backup=fail)
        self.assertEqual((rc, out, err.splitlines()), (1, '', [wording.I30, expected_list_command('/fictional copies')]))
        rc, out, err = self.invoke(['--json'], make_backup=fail)
        self.assertEqual(json.loads(err), {'error': 'published_unconfirmed', 'folder': '/fictional-copy', 'events': []})

    def test_check_command_quotes_paths_for_the_platform(self):
        from argparse import Namespace
        args = Namespace(state_dir='/fictional state', to='/fictional copies')
        words = ['duplum', 'storage', 'backup', '--state-dir', args.state_dir, '--list', '--to', args.to]
        for platform in ('nt', 'posix'):
            with self.subTest(platform=platform), patch.object(storage_backup.os, 'name', platform):
                expected = subprocess.list2cmdline(words) if platform == 'nt' else shlex.join(words)
                self.assertEqual(storage_backup._list_command(args), expected)
        if os.name == 'nt':
            self.assertEqual(storage_backup._list_command(args), subprocess.list2cmdline(words))
        else:
            self.assertEqual(shlex.split(storage_backup._list_command(args)), words)

    def test_ctrl_c_is_approved_refusal(self):
        def fail(*a, **k):
            raise KeyboardInterrupt()
        self.assertEqual(self.invoke(make_backup=fail), (1, '', wording.I11 + '\n'))

    def test_invalid_remove_is_refused_before_storage(self):
        def forbidden(*a, **k):
            self.fail('invalid name reached storage')
        self.assertEqual(self.invoke(['--remove', 'bad\nname'], remove_backup=forbidden), (1, '', wording.I16['not_backup'] + '\n'))

    def test_help_has_the_approved_description_and_options(self):
        with redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stopped:
                command.main(['storage', 'backup', '--help'])
        self.assertEqual(stopped.exception.code, 0)
        self.assertIn('storage backup', out.getvalue())
        for sentence in (wording.I33, wording.I33_TO, wording.I33_LIST, wording.I33_REMOVE, wording.I33_JSON, wording.I33_STATE):
            self.assertIn(sentence, out.getvalue())
        self.assertIn('--state-dir FOLDER', out.getvalue())
        self.assertIn('--remove NAME', out.getvalue())

    def test_arguments_are_required_and_actions_exclusive(self):
        for args in (['storage','backup'], ['storage','backup','--state-dir',STATE,'--list','--remove',NAME]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as stopped:
                    command.main(args)
                self.assertEqual(stopped.exception.code, 2)
                self.assertNotIn('invalid_arguments', err.getvalue())
                self.assertIn('error:', err.getvalue())
                self.assertIn('--state-dir' if len(args) == 2 else '--remove', err.getvalue())

    def test_real_unsplit_and_split_cli_copies_then_lists_and_removes(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
        for split in (False, True):
            with self.subTest(split=split):
                fixture = fixtures['CohortTests']()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                if split:
                    fixture.split()
                before = fixture.bytes()
                def actual(extra):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        rc = command.main(['storage', 'backup', '--state-dir', str(fixture.root)] + extra)
                    return rc, out.getvalue(), err.getvalue()
                rc, out, err = actual(['--json'])
                self.assertEqual((rc, err), (0, ''))
                first = json.loads(out)['backup']
                self.assertEqual(backup.read_manifest(first)['layout'], 'split' if split else 'unsplit')
                rc, out, err = actual(['--list', '--json'])
                self.assertEqual((rc, err), (0, ''))
                self.assertEqual(len(json.loads(out)['backups']), 1)
                rc, out, err = actual(['--remove', os.path.basename(first)])
                self.assertEqual((rc, out, err), (1, '', wording.I14 + '\n'))
                rc, out, err = actual(['--json'])
                self.assertEqual((rc, err), (0, ''))
                rc, out, err = actual(['--remove', os.path.basename(first)])
                self.assertEqual((rc, out, err), (0, wording.I13.format(name=os.path.basename(first)) + '\n', ''))
                for name, raw in before.items():
                    self.assertEqual((fixture.root / name).read_bytes(), raw)

    def test_human_list_marks_a_same_size_damaged_attachment(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
        fixture = fixtures['CohortTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.write(fixture.root / 'attachments/objects' / ('a' * 32), b'fictional attachment')
        path = backup.make_backup(str(fixture.root))
        manifest = backup.read_manifest(path)
        name = next(item for item in manifest['files'] if item.startswith('attachments/objects/'))
        copied = Path(path) / name
        data = copied.read_bytes()
        self.assertTrue(data)
        copied.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = command.main(['storage', 'backup', '--state-dir', str(fixture.root), '--list'])
        self.assertEqual((rc, err.getvalue()), (0, ''))
        self.assertIn(', made by you, damaged: ' + Path(path).name, out.getvalue())

    def test_durable_backup_is_not_reported_stopped_by_late_interrupt(self):
        from contextlib import contextmanager
        fixtures = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
        fixture = fixtures['CohortTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original = backup.storage.check_pair_offline
        @contextmanager
        def interrupted_exit(*args, **kwargs):
            with original(*args, **kwargs) as cohort:
                yield cohort
            raise KeyboardInterrupt()
        out, err = io.StringIO(), io.StringIO()
        with patch.object(backup.storage, 'check_pair_offline', interrupted_exit), redirect_stdout(out), redirect_stderr(err):
            rc = command.main(['storage', 'backup', '--state-dir', str(fixture.root)])
        self.assertEqual((rc, err.getvalue()), (0, ''))
        self.assertEqual(out.getvalue().splitlines()[0], wording.I1)
        self.assertEqual(len(backup.list_backups(str(fixture.root / 'backups'))), 1)

    def test_failed_output_does_not_claim_the_committed_copy_was_not_kept(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
        fixture = fixtures['CohortTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        class BrokenOutput(io.StringIO):
            def write(self, value):
                raise BrokenPipeError()
        err = io.StringIO()
        with redirect_stdout(BrokenOutput()), redirect_stderr(err):
            rc = command.main(['storage', 'backup', '--state-dir', str(fixture.root)])
        self.assertEqual(rc, 1)
        lines = err.getvalue().splitlines()
        self.assertEqual(lines[0], wording.I1)
        self.assertEqual(len(backup.list_backups(str(fixture.root / 'backups'))), 1)
        self.assertEqual(backup.read_manifest(lines[1])['layout'], 'unsplit')
        self.assertNotIn(wording.I8, err.getvalue())
        self.assertNotIn(wording.I11, err.getvalue())

    def test_native_display_splits_inventory_paths_and_normalizes_default_folder(self):
        import ntpath
        from types import SimpleNamespace
        state = 'C:/fictional-state'
        args = SimpleNamespace(state_dir=state, to=None, remove=None, list=True, json=False)
        with patch.object(storage_backup.os, 'path', ntpath):
            lines = storage_backup._sentences('stray', {'paths': ('attachments/objects/notes.txt',)}, args)
            self.assertEqual(lines, [wording.I17, r'C:\fictional-state\attachments\objects\notes.txt'])
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), patch.object(backup, 'list_backups', return_value=[]) as listed:
                rc = storage_backup.run(args)
            listed.assert_called_once_with(r'C:\fictional-state\backups')
            self.assertEqual((rc, out.getvalue().splitlines(), err.getvalue()),
                             (0, [wording.I19B, r'C:\fictional-state\backups'], ''))

    def test_new_refusals_and_operation_specific_endings(self):
        cases = [
            ('source_overlap', {}, [], [wording.I16D]),
            ('destination_missing', {}, [], [wording.I16E]),
            ('destination_link', {}, [], [wording.I16F]),
            ('backup_busy', {}, [], [wording.I18]),
            ('stray', {'paths': ('attachments/objects/.rogue',)}, [], [wording.I17, os.path.join(STATE, 'attachments', 'objects', '.rogue')]),
            ('stray', {'paths': ('attachments/objects/.one', 'attachments/objects/.two')}, [], [wording.I17_MANY, os.path.join(STATE, 'attachments', 'objects', '.one'), os.path.join(STATE, 'attachments', 'objects', '.two')]),
            ('remove_interrupted', {}, ['--remove', NAME], [wording.I31, expected_list_command()]),
            ('damaged_backup', {'path': '/fictional-copy/' + NAME}, ['--remove', NAME], [wording.I32, '/fictional-copy/' + NAME]),
        ]
        for kind in ('private', 'local_disk', 'destination_link', 'destination_missing', 'source_overlap'):
            for flags, ending in ((['--remove', NAME], 'so nothing was removed.'), (['--list'], 'so it was not read.')):
                sentence = {'destination_link': wording.I16F, 'destination_missing': wording.I16E, 'source_overlap': wording.I16D}.get(kind, wording.I16.get(kind))
                cases.append((kind, {}, flags, [sentence.replace('so no backup was made.', ending)]))
        for kind, details, flags, expected in cases:
            with self.subTest(kind=kind, flags=flags):
                def fail(*a, **k):
                    raise backup.BackupError(kind, **details)
                rc, out, err = self.invoke(flags, make_backup=fail, remove_backup=fail, list_backups=fail)
                self.assertEqual((rc, out, err.splitlines()), (1, '', expected))

    def test_space_rounds_in_decimal_units_and_distinguishes_filled_disk(self):
        cases = [
            ({'needed': 1_100_000_001, 'free': 300_999_999}, 'It needs about 1.2 GB. 300 MB is free.'),
            ({'needed': 1_100_000_000, 'free': 1_199_999_999}, 'It needs about 1100 MB. 1199 MB is free.'),
            ({'needed': 999_000_001, 'free': 999_000_000}, 'It needs about 1000 MB. 999 MB is free.'),
            ({'needed': 1_100_000_001, 'free': 123, 'filled': True}, 'The disk filled up while it was being made. It needs about 1.2 GB.'),
        ]
        for details, expected in cases:
            with self.subTest(details=details):
                self.assertEqual(storage_backup._space_lines(details), [wording.I3, expected])
        self.assertEqual(storage_backup._space_lines({'filled': True}), [wording.I3])

    def test_list_checks_each_backup_and_uses_ordinal_not_clock(self):
        from datetime import datetime, timezone, timedelta
        records = [
            {'name': NAME, 'ordinal': 9, 'created': '2026-12-29T11:19:00Z', 'kind': 'manual'},
            {'name': '20261227T090200Z-pre-move-abcde123', 'ordinal': 10, 'created': '2026-12-27T09:02:00Z', 'kind': 'pre-move'},
        ]
        checked = []
        def verify(folder, name):
            checked.append((folder, name))
            if name == NAME:
                raise backup.BackupError('verification')
        class LocalDate:
            def __init__(self, value):
                self.value = value
            @staticmethod
            def fromisoformat(value):
                return LocalDate(datetime.fromisoformat(value))
            def astimezone(self):
                return self.value.astimezone(timezone(timedelta(hours=2)))
        with patch.object(storage_backup, 'datetime', LocalDate):
            rc, out, err = self.invoke(['--list'], list_backups=lambda p: records, verify_backup=verify)
        self.assertEqual((rc, err), (0, ''))
        self.assertEqual(out.splitlines(), [wording.I19_MANY,
            '27 Dec 2026 at 11:02, made before the move: ' + records[1]['name'],
            '29 Dec 2026 at 13:19, made by you, damaged: ' + NAME,
            wording.I19_LOCATION_MANY, os.path.join(STATE, 'backups')])
        self.assertEqual(checked, [(os.path.join(STATE, 'backups'), records[1]['name']), (os.path.join(STATE, 'backups'), NAME)])

    def test_legacy_backup_listing_ends_with_approved_restore_limit(self):
        record = {'name': NAME, 'version': 1, 'ordinal': 1,
                  'created': '2026-12-30T08:15:00Z', 'kind': 'manual'}
        def unsupported(*args):
            raise backup.BackupError('verification')
        rc, out, err = self.invoke(['--list'], list_backups=lambda p: [record], verify_backup=unsupported)
        self.assertEqual((rc, err), (0, ''))
        self.assertTrue(out.splitlines()[1].endswith('cannot be restored by this version'))
        self.assertNotIn('damaged', out)
        self.assertEqual(wording.I35_SUFFIX, 'cannot be restored by this version')

    def test_incomplete_attachment_record_uses_exact_approved_refusal(self):
        def incomplete(*args, **kwargs):
            raise backup.BackupError('attachments_incomplete')
        rc, out, err = self.invoke(make_backup=incomplete)
        self.assertEqual((rc, out), (1, ''))
        self.assertEqual(err.splitlines(), ["Motet's record of the files you sent to agents is incomplete, so no backup was made. Nothing was changed."])
        self.assertEqual(err.strip(), wording.I36)

    def test_single_and_empty_human_list(self):
        rc, out, err = self.invoke(['--list'], list_backups=lambda p: [])
        self.assertEqual((rc, out.splitlines(), err), (0, [wording.I19B, os.path.join(STATE, 'backups')], ''))
        record = {'name': NAME, 'ordinal': 1, 'created': '2026-12-30T08:15:00Z', 'kind': 'manual'}
        rc, out, err = self.invoke(['--list'], list_backups=lambda p: [record], verify_backup=lambda *a: record)
        self.assertEqual((rc, err), (0, ''))
        self.assertEqual(out.splitlines()[0], wording.I19_ONE)
        self.assertEqual(out.splitlines()[-2:], [wording.I19_LOCATION_ONE, os.path.join(STATE, 'backups')])

    def test_failed_output_falls_back_for_remove_list_and_stays_quiet_if_both_fail(self):
        class BrokenOutput(io.StringIO):
            def write(self, value):
                raise BrokenPipeError()
        for flags, operation, expected in (
                (['--remove', NAME], 'remove_backup', [wording.I13.format(name=NAME)]),
                (['--list'], 'list_backups', [wording.I19B, os.path.join(STATE, 'backups')])):
            with self.subTest(flags=flags):
                err = io.StringIO()
                with redirect_stdout(BrokenOutput()), redirect_stderr(err), patch.object(backup, operation, return_value=[]):
                    rc = command.main(['storage', 'backup', '--state-dir', STATE] + flags)
                self.assertEqual((rc, err.getvalue().splitlines()), (1, expected))
        with redirect_stdout(BrokenOutput()), redirect_stderr(BrokenOutput()), patch.object(backup, 'make_backup', return_value='/fictional-copy'):
            self.assertEqual(command.main(['storage', 'backup', '--state-dir', STATE]), 1)

    def test_closed_output_and_error_output_do_not_change_the_result(self):
        closed = io.StringIO()
        closed.close()
        err = io.StringIO()
        with redirect_stdout(closed), redirect_stderr(err), patch.object(backup, 'make_backup', return_value='/fictional-copy'):
            self.assertEqual(command.main(['storage', 'backup', '--state-dir', STATE]), 1)
        self.assertEqual(err.getvalue().splitlines(), [wording.I1, '/fictional-copy'])
        with redirect_stdout(closed), redirect_stderr(closed), patch.object(backup, 'make_backup', return_value='/fictional-copy'):
            self.assertEqual(command.main(['storage', 'backup', '--state-dir', STATE]), 1)

    def test_make_not_backup_is_never_reported_as_a_remove(self):
        def fail(*a, **k):
            raise backup.BackupError('not_backup')
        self.assertEqual(self.invoke(make_backup=fail), (1, '', wording.I8 + '\n'))

    def test_status_help_and_errors_are_standard_argparse(self):
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as stopped:
            command.main(['--help'])
        self.assertEqual(stopped.exception.code, 0)
        self.assertIn('Commands for the standalone bridge package.', out.getvalue())
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            command.main(['storage', 'status', '--help'])
        self.assertIn('--state-dir STATE_DIR', out.getvalue())
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stopped:
            command.main(['storage', 'status'])
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn('error: the following arguments are required: --state-dir', err.getvalue())
        self.assertNotIn('invalid_arguments', err.getvalue())

    def test_backup_import_stays_lazy_for_status(self):
        with patch.object(command.storage, 'status', return_value={'state':'legacy'}), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(command.main(['storage','status','--state-dir', STATE]), 0)
        self.assertEqual(json.loads(out.getvalue()), {'state':'legacy'})

    def test_backup_closed_streams_work_in_an_ordinary_terminal_environment(self):
        with patch.dict(os.environ, {'TERM': 'xterm-256color'}):
            os.environ.pop('NO_COLOR', None)
            os.environ.pop('FORCE_COLOR', None)
            self.test_closed_output_and_error_output_do_not_change_the_result()

    def test_status_parser_help_and_errors_match_the_original_parser(self):
        import argparse
        def original(arguments):
            parser = argparse.ArgumentParser(description=command.__doc__, allow_abbrev=False)
            commands = parser.add_subparsers(dest='command', required=True, metavar='{storage}')
            storage = commands.add_parser('storage', allow_abbrev=False)
            actions = storage.add_subparsers(dest='action', required=True)
            status = actions.add_parser('status', help='Inspect existing private records without changing them', allow_abbrev=False)
            status.add_argument('--state-dir', required=True)
            parser.parse_args(arguments)
        def capture(function, arguments):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
                function(arguments)
            return stopped.exception.code, out.getvalue(), err.getvalue()
        for arguments in (['--help'], ['storage', '--help'], ['storage', 'status', '--help'],
                          [], ['storage'], ['storage', 'status'], ['storage', 'unknown']):
            with self.subTest(arguments=arguments):
                self.assertEqual(capture(command.main, arguments), capture(original, arguments))

    def test_status_does_not_import_the_backup_parser(self):
        import builtins
        native = builtins.__import__
        def guarded(name, globals=None, locals=None, fromlist=(), level=0):
            if 'storage_backup' in (fromlist or ()):
                raise AssertionError('Status imported backup command parsing')
            return native(name, globals, locals, fromlist, level)
        with patch.object(builtins, '__import__', guarded), patch.object(command.storage, 'status',
                return_value={'state': 'legacy'}), redirect_stdout(io.StringIO()):
            self.assertEqual(command.main(['storage', 'status', '--state-dir', STATE]), 0)

    def test_interrupted_retention_is_reported_after_the_durable_backup(self):
        def make(*args, **kwargs):
            kwargs['on_event']('remove_interrupted', {'name': NAME, 'path': '/fictional hidden path'})
            kwargs['on_event']('removed_backup', {'name': NAME})
            return '/fictional-copy'
        rc, out, err = self.invoke(make_backup=make)
        self.assertEqual((rc, err), (0, ''))
        self.assertEqual(out.splitlines(), [wording.I1, '/fictional-copy', wording.I31,
            expected_list_command(), wording.I12.format(name=NAME)])
        rc, out, err = self.invoke(['--json'], make_backup=make)
        self.assertEqual((rc, err), (0, ''))
        self.assertEqual(json.loads(out)['events'], [
            {'event': 'remove_interrupted', 'name': NAME}, {'event': 'removed_backup', 'name': NAME}])
        self.assertNotIn('fictional hidden path', out)

    def test_existing_backup_destinations_refuse_before_creation_with_approved_lines(self):
        for kind, sentence in (('destination_backup', wording.I16G), ('destination_inside_backup', wording.I16H)):
            for removing, listing in ((None, False), (NAME, False), (None, True)):
                args = command.argparse.Namespace(remove=removing, list=listing)
                with self.subTest(kind=kind, removing=removing, listing=listing):
                    self.assertEqual(storage_backup._sentences(kind, {}, args), [sentence])
        fixtures = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
        fixture = fixtures['CohortTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        image = Path(backup.make_backup(fixture.root))
        def snapshot():
            return {path.relative_to(fixture.root).as_posix():
                None if path.is_dir() else path.read_bytes() for path in fixture.root.rglob('*')}
        before = snapshot()
        for destination, sentence in ((image, wording.I16G), (image / 'uncreated-child', wording.I16H)):
            with self.subTest(destination=destination):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = command.main(['storage', 'backup', '--state-dir', str(fixture.root), '--to', str(destination)])
                self.assertEqual((rc, out.getvalue(), err.getvalue()), (1, '', sentence + '\n'))
                self.assertEqual(snapshot(), before)

    def test_real_verification_and_human_list_ignore_regular_clutter_at_each_level(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
        fixture = fixtures['CohortTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.write(fixture.root / 'attachments/objects' / ('a' * 32), b'fictional attachment')
        image = Path(backup.make_backup(fixture.root))
        clutter = (image / '.DS_Store', image / '._root',
                   image / 'attachments/objects/.DS_Store', image / 'attachments/objects/._attachment')
        for path in clutter:
            fixture.write(path, b'fictional system clutter')
            if os.name != 'nt':
                path.chmod(0o644)
        self.assertEqual(backup.verify_backup(image)['name'], image.name)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = command.main(['storage', 'backup', '--state-dir', str(fixture.root), '--list'])
        self.assertEqual((rc, err.getvalue()), (0, ''))
        self.assertIn(image.name, out.getvalue())
        self.assertNotIn(wording.I19_DAMAGED, out.getvalue())
        for path in clutter:
            self.assertEqual(path.read_bytes(), b'fictional system clutter')

    def test_real_ordinary_attachment_name_refuses_before_destination_creation(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
        fixture = fixtures['CohortTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        stray = fixture.root / 'attachments/objects/notes.txt'
        fixture.write(stray, b'fictional owner notes')
        destination = fixture.root.parent / 'uncreated-backups'
        before = fixture.bytes()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = command.main(['storage', 'backup', '--state-dir', str(fixture.root), '--to', str(destination)])
        self.assertEqual((rc, out.getvalue(), err.getvalue().splitlines()),
            (1, '', [wording.I17, str(stray)]))
        self.assertFalse(destination.exists())
        for name, raw in before.items():
            self.assertEqual((fixture.root / name).read_bytes(), raw)

    def test_backup_path_constructs_no_argparse_objects_for_any_output_stream(self):
        class NonTerminal(io.StringIO):
            def isatty(self):
                raise AssertionError('Backup inspected terminal capabilities')
            def fileno(self):
                raise AssertionError('Backup inspected a terminal descriptor')
        for kind in ('open', 'closed', 'non-terminal', 'both-closed'):
            with self.subTest(kind=kind), no_argparse_objects():
                out = NonTerminal() if kind == 'non-terminal' else io.StringIO()
                err = io.StringIO()
                if kind in ('closed', 'both-closed'):
                    out.close()
                if kind == 'both-closed':
                    err.close()
                with redirect_stdout(out), redirect_stderr(err), patch.object(backup, 'make_backup',
                        return_value='/fictional-copy') as made:
                    result = command.main(['storage', 'backup', '--state-dir', STATE])
                made.assert_called_once()
                self.assertEqual(result, 1 if kind in ('closed', 'both-closed') else 0)
                if kind in ('open', 'non-terminal'):
                    self.assertEqual((out.getvalue(), err.getvalue()), (wording.I1 + '\n/fictional-copy\n', ''))
                elif kind == 'closed':
                    self.assertEqual(err.getvalue(), wording.I1 + '\n/fictional-copy\n')

    def test_backup_help_and_argument_errors_construct_no_argparse_objects(self):
        for flag in ('--help', '-h'):
            with self.subTest(flag=flag), no_argparse_objects(), redirect_stdout(io.StringIO()) as out:
                with self.assertRaises(SystemExit) as stopped:
                    command.main(['storage', 'backup', flag])
                self.assertEqual(stopped.exception.code, 0)
                for sentence in (wording.I33, wording.I33_TO, wording.I33_LIST, wording.I33_REMOVE,
                                 wording.I33_JSON, wording.I33_STATE):
                    self.assertIn(sentence, out.getvalue())
                self.assertNotIn('\x1b[', out.getvalue())
        with no_argparse_objects(), redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as stopped:
                command.main(['storage', 'backup', '--state-dir', STATE, '--unknown'])
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn('error:', err.getvalue())
            self.assertIn('--unknown', err.getvalue())

    def test_small_backup_parser_preserves_flag_values_order_and_defaults(self):
        cases = (
            (['--state-dir', STATE], dict(state_dir=STATE, to=None, remove=None, list=False, json=False)),
            (['--json', '--to=/fictional copies', '--state-dir=/fictional state', '--list'],
             dict(state_dir='/fictional state', to='/fictional copies', remove=None, list=True, json=True)),
            (['--state-dir', STATE, '--remove=' + NAME, '--json'],
             dict(state_dir=STATE, to=None, remove=NAME, list=False, json=True)),
            (['--state-dir', '/first', '--state-dir=/last', '--to', '/first-copies', '--to=/last-copies',
              '--json', '--json', '--list', '--list'],
             dict(state_dir='/last', to='/last-copies', remove=None, list=True, json=True)),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments), no_argparse_objects():
                parsed = storage_backup.parse_args(arguments)
                self.assertEqual({key: getattr(parsed, key) for key in expected}, expected)

    def test_small_backup_parser_rejects_missing_unknown_and_conflicting_flags(self):
        cases = (
            ([], '--state-dir'),
            (['--state-dir'], '--state-dir'),
            (['--state-dir', STATE, '--to'], '--to'),
            (['--state-dir', STATE, '--remove'], '--remove'),
            (['--state-dir', STATE, '--sta', '/other'], '--sta'),
            (['--state-dir', STATE, 'unexpected'], 'unexpected'),
            (['--state-dir', STATE, '--json=yes'], '--json'),
            (['--state-dir', STATE, '--list=yes'], '--list'),
            (['--state-dir', STATE, '--list', '--remove', NAME], '--remove'),
            (['--state-dir', STATE, '--remove', NAME, '--list'], '--list'),
        )
        for arguments, named in cases:
            with self.subTest(arguments=arguments), no_argparse_objects(), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as stopped:
                    storage_backup.parse_args(arguments)
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn('error:', err.getvalue())
                self.assertIn(named, err.getvalue())


if __name__ == '__main__':
    unittest.main()
