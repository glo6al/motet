"""Real CLI confirmations reconcile and preserve the shared generation namespace."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import motet_self as writer
import private_storage as storage
from test_motet_self_failures import fictional_home
import test_motet_self_cli as cli_fixtures


class ConfirmBoundaryTests(unittest.TestCase):
    def reserve(self, case, kind, number):
        with storage.open_folder(str(case.root / '.history'), private=True, writable=True) as hist:
            if kind == 'w':
                hist.mkdir('writethrough')
                with hist.folder('writethrough', private=True, writable=True) as place:
                    place.mkdir(str(number))
                return case.root / '.history' / 'writethrough' / str(number)
            with hist.folder('changes', private=True, writable=True) as place:
                name = '%s%d.json' % (kind, number)
                fd = place.open_or_create(name)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(b'{}\n')
                return case.root / '.history' / 'changes' / name

    def confirm_boundary(self, operation):
        for reserved in ('g', 'c', 'o', 'w'):
            with self.subTest(operation=operation, reserved=reserved), fictional_home() as case:
                case.install()
                if operation == 'install':
                    case.refresh()
                    args = {'source': str(case.source)}
                    command = ['install', '--from', str(case.source)]
                elif operation == 'activate':
                    case.edit('RULES.md', 'Fictional owner-edited rules.\n')
                    case.scan()
                    args = {'changes': {'RULES.md': 2}}
                    command = ['activate', 'RULES.md=2']
                else:
                    args = {'to': 1}
                    command = ['repair', '--to', '1']
                occupied = self.reserve(case, reserved, 7)
                plan = case.plan(operation, args)
                self.assertEqual(plan.refusals, [])
                self.assertEqual(plan.highest_number, 7)
                trace = []
                reconcile, publish_owned = writer._reconcile_held, writer._publish_owned

                def part_a(*args, **kwargs):
                    trace.append('reconcile')
                    return reconcile(*args, **kwargs)

                def ownership(*args, **kwargs):
                    self.assertIn('reconcile', trace, 'Ownership was published before activation reconciliation.')
                    trace.append('owned')
                    return publish_owned(*args, **kwargs)

                output, error = io.StringIO(), io.StringIO()
                cli = cli_fixtures.load_cli()
                with patch.object(writer, '_reconcile_held', side_effect=part_a), \
                        patch.object(writer, '_publish_owned', side_effect=ownership), \
                        redirect_stdout(output), redirect_stderr(error):
                    code = cli.main(command + ['--confirm', plan.id], home=str(case.home), release_root=str(case.release))
                self.assertEqual((code, error.getvalue()), (0, ''))
                self.assertEqual(trace, ['reconcile', 'owned'])
                self.assertIn('Restart Motet to apply.', output.getvalue())
                self.assertEqual(case.activation()['generation'], 8)
                self.assertTrue(case.manifest(8).is_file())
                ownership_record = case.root / '.history' / 'changes' / 'o8.json'
                self.assertEqual(json.loads(ownership_record.read_bytes()),
                                 {'schema': 1, 'generation': 8, 'owned': dict.fromkeys(case.files)})
                if reserved == 'w':
                    self.assertTrue(occupied.is_dir())
                    self.assertEqual(list(occupied.iterdir()), [])
                else:
                    self.assertEqual(occupied.read_bytes(), b'{}\n')

    def test_install_confirm_reconciles_allocates_above_reserved_records_and_writes_ownership(self):
        self.confirm_boundary('install')

    def test_activate_confirm_reconciles_allocates_above_reserved_records_and_writes_ownership(self):
        self.confirm_boundary('activate')

    def test_repair_confirm_reconciles_allocates_above_reserved_records_and_writes_ownership(self):
        self.confirm_boundary('repair')


if __name__ == '__main__':
    unittest.main()
