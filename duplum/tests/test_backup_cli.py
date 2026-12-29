"""Backup CLI preserves approved sentences and never prints exception content."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
import runpy
from pathlib import Path
import unittest
from unittest.mock import patch

from duplum import __main__ as command
from duplum import backup
from duplum.cli import storage_backup, backup_wording as wording

NAME = '20261230T081500Z-manual-3f9a0c12'
STATE = '/fictional-state'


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

    def test_done_only_after_make_returns(self):
        def make(state, **kwargs):
            self.assertEqual(state, STATE)
            self.assertIsNone(kwargs['to'])
            return STATE + '/backups/' + NAME
        rc, out, err = self.invoke(make_backup=make)
        self.assertEqual((rc, out, err), (0, wording.I1 + '\n' + STATE + '/backups/' + NAME + '\n', ''))

    def test_json_done_is_machine_only(self):
        rc, out, err = self.invoke(['--json'], make_backup=lambda *a, **k: '/fictional-copy')
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {'backup': '/fictional-copy', 'events': []})
        self.assertEqual(err, '')

    def test_events_are_printed_at_callback_time(self):
        def make(*args, **kwargs):
            kwargs['on_event']('cleared_partial', {'name': NAME + '.partial'})
            kwargs['on_event']('removed_backup', {'name': NAME})
            return '/fictional-copy'
        rc, out, err = self.invoke(make_backup=make)
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines(), [wording.I10, wording.I12.format(name=NAME), wording.I1, '/fictional-copy'])
        self.assertEqual(err, '')

    def test_remove_and_list_use_custom_folder(self):
        calls = []
        def remove(folder, name):
            calls.append((folder, name)); return True
        rc, out, err = self.invoke(['--to', '/fictional-copies', '--remove', NAME], remove_backup=remove)
        self.assertEqual((rc, out, err), (0, wording.I13.format(name=NAME) + '\n', ''))
        self.assertEqual(calls, [('/fictional-copies', NAME)])
        rc, out, err = self.invoke(['--to', '/fictional-copies', '--list'], list_backups=lambda p: [{'name': NAME}])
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
            ('space', {'needed': 1234, 'free': 2}, [wording.I3,'1234','2']),
            ('missing', {}, [wording.E14, wording.I9]),
            ('origin', {}, [wording.E15, wording.I9]),
            ('marker', {}, [wording.E15, wording.I9]),
            ('reader', {}, [wording.E31, wording.I9]),
            ('only_backup', {}, [wording.I14]),
            ('newest_pre_move', {}, [wording.I15]),
            ('not_backup', {}, [wording.I16['not_backup']]),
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

    def test_uncertain_publication_uses_only_machine_state(self):
        def fail(*a, **k):
            raise backup.BackupError('published_unconfirmed', folder='/fictional-copy')
        for flags in ([], ['--json']):
            with self.subTest(flags=flags):
                rc, out, err = self.invoke(flags, make_backup=fail)
                self.assertEqual((rc, out), (1, ''))
                self.assertEqual(json.loads(err), {'error': 'published_unconfirmed', 'folder': '/fictional-copy', 'events': []})
                self.assertNotIn(wording.I1, err)
                self.assertNotIn(wording.I8, err)

    def test_ctrl_c_is_approved_refusal(self):
        def fail(*a, **k):
            raise KeyboardInterrupt()
        self.assertEqual(self.invoke(make_backup=fail), (1, '', wording.I11 + '\n'))

    def test_invalid_remove_is_refused_before_storage(self):
        def forbidden(*a, **k):
            self.fail('invalid name reached storage')
        self.assertEqual(self.invoke(['--remove', 'bad\nname'], remove_backup=forbidden), (1, '', wording.I16['not_backup'] + '\n'))

    def test_help_is_grammar_without_unapproved_prose(self):
        with redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stopped:
                command.main(['storage', 'backup', '--help'])
        self.assertEqual(stopped.exception.code, 0)
        self.assertTrue(out.getvalue().startswith('usage: duplum storage backup'))
        self.assertNotIn('show this help', out.getvalue())

    def test_arguments_are_required_and_actions_exclusive(self):
        for args in (['storage','backup'], ['storage','backup','--state-dir',STATE,'--list','--remove',NAME]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as stopped:
                    command.main(args)
                self.assertEqual(stopped.exception.code, 2)
                self.assertTrue(err.getvalue().endswith('invalid_arguments\n'))
                self.assertNotIn('error:', err.getvalue())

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
                rc, out, err = actual(['--list'])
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
        report = json.loads(err.getvalue())
        self.assertEqual(report['error'], 'output_unavailable')
        self.assertEqual(len(backup.list_backups(str(fixture.root / 'backups'))), 1)
        self.assertEqual(backup.read_manifest(report['backup'])['layout'], 'unsplit')
        self.assertNotIn(wording.I8, err.getvalue())
        self.assertNotIn(wording.I11, err.getvalue())

    def test_backup_import_stays_lazy_for_status(self):
        with patch.object(command.storage, 'status', return_value={'state':'legacy'}), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(command.main(['storage','status','--state-dir', STATE]), 0)
        self.assertEqual(json.loads(out.getvalue()), {'state':'legacy'})


if __name__ == '__main__':
    unittest.main()
