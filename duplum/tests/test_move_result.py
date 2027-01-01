"""Move results expose only the approved wording row and optional backup metadata."""
from dataclasses import FrozenInstanceError, asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from duplum import move_coordinator, private_storage, storage
from duplum.move_result import BackupRefused, MoveResult, _backup_details, result_for, split_origin


_ORIGIN = 123
_BACKUP = '20261231T140506Z-pre-move-deadbeef'
_STAMP = datetime(2026, 12, 31, 14, 5, 6, tzinfo=timezone.utc)


class MoveResultTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve() / 'fictional-state'
        private_storage.make_private_folder(str(self.directory))
        self.h = self.directory / storage.HOST_DATABASE
        self.info = self.directory / 'duplum-move.json'

    def write(self, path, body):
        if not path.exists():
            fd = private_storage.create_private_file(str(path))
            os.close(fd)
        path.write_bytes(body)

    def host(self, state='split', *, origin=_ORIGIN):
        raw = bytearray(100)
        raw[:16] = b'SQLite format 3\0'
        values = storage.encode_host_marker(origin, storage.CURRENT_READER, state)
        raw[60:64] = values['user_version'].to_bytes(4, 'big')
        raw[68:72] = values['application_id'].to_bytes(4, 'big')
        self.write(self.h, raw)

    def information(self, **changes):
        value = dict(version=1, origin=_ORIGIN, backup=_BACKUP, owner_changes_frontier=31)
        value.update(changes)
        self.write(self.info, json.dumps(value).encode('utf-8'))

    def test_each_current_outcome_has_its_own_wording_row(self):
        rows = (
            ('moved', 'E17'), ('finished_pending', 'E32b'), ('waits', 'E12'),
            ('commit_unknown', 'E32'), ('finish_later', 'E32'), ('unrecognised', 'E35'),
            ('layout_unplaced', 'E38'), ('superjournal', 'E38'),
            ('origin', 'E15'), ('partner_missing', 'E14'), ('storage_unsupported', 'E37'),
            ('fresh', None), ('already_moved', None), ('host_prepared', 'E38'), ('backup', None),
            ('unavailable', None),
        )
        for outcome, row in rows:
            with self.subTest(outcome=outcome):
                directory = str(self.directory)
                with patch.object(move_coordinator, '_move_records', return_value=outcome) as move, \
                        patch.object(move_coordinator, 'result_for', wraps=result_for) as wrap:
                    result = move_coordinator.move_records(
                        directory, host_lock_fd=17, backups=None, inputs=None)
                move.assert_called_once_with(directory, host_lock_fd=17, backups=None, inputs=None,
                                             reader=storage.CURRENT_READER)
                wrap.assert_called_once_with(outcome, directory, reader=storage.CURRENT_READER)
                self.assertEqual(result, MoveResult(outcome, row))
                expected_settings = {'E14': 'B8', 'E15': 'B8', 'E32': 'B10', 'E35': 'B11',
                                     'E37': 'B11', 'E38': 'B12'}
                self.assertEqual(result.settings_row, expected_settings.get(row))
        with self.assertRaisesRegex(ValueError, '^Unknown records move outcome'):
            result_for('/fictional/path', str(self.directory))

    def test_prepared_host_always_uses_the_short_e38_form(self):
        self.host()
        self.information()
        with patch.object(storage, 'read_host_header', side_effect=AssertionError('Unexpected header read')):
            result = result_for('host_prepared', str(self.directory), host_origin=_ORIGIN)
        self.assertEqual(result, MoveResult('host_prepared', 'E38'))

    def test_invalid_backup_rows_do_not_expose_caller_details(self):
        for row in (['I8'], 'I1', 'I6', 'I7', 'I38', 'E12', '/fictional/path'):
            with self.subTest(row=row):
                result = result_for(BackupRefused(row), str(self.directory))
                self.assertEqual(result, MoveResult('backup'))

    def test_only_allowed_rows_receive_verified_information_without_sqlite(self):
        self.host()
        self.information()
        with patch.object(storage, '_connect', side_effect=AssertionError('Unexpected SQLite')):
            for outcome, row in (('moved', 'E17'), ('finished_pending', 'E32b'),
                                 ('commit_unknown', 'E32'), ('finish_later', 'E32'),
                                 ('layout_unplaced', 'E38'), ('superjournal', 'E38')):
                with self.subTest(outcome=outcome):
                    value = result_for(outcome, str(self.directory))
                    self.assertEqual(value, MoveResult(outcome, row, _BACKUP, _STAMP))
                    self.assertEqual(set(asdict(value)), {'outcome', 'row', 'backup', 'moved_at', 'follow_up_row'})
                    with self.assertRaises(FrozenInstanceError):
                        value.backup = 'fictional'
            self.assertEqual(_backup_details('E43', str(self.directory), _ORIGIN), (_BACKUP, _STAMP))
        with patch.object(storage, '_status_move_backup', side_effect=AssertionError('Unexpected info read')):
            for outcome in ('already_moved', 'waits', 'origin', 'partner_missing',
                            'unrecognised', 'storage_unsupported', 'host_prepared', 'backup', 'unavailable'):
                with self.subTest(outcome=outcome):
                    self.assertIsNone(result_for(outcome, str(self.directory)).backup)

    def test_both_restart_outcomes_keep_settings_when_move_information_is_missing(self):
        self.host()
        for outcome in ('commit_unknown', 'finish_later'):
            with self.subTest(outcome=outcome):
                self.information()
                with_info = result_for(outcome, str(self.directory))
                self.assertEqual(with_info, MoveResult(outcome, 'E32', _BACKUP, _STAMP))
                self.assertEqual(with_info.settings_row, 'B10')
                self.info.unlink()
                without_info = result_for(outcome, str(self.directory))
                self.assertEqual(without_info, MoveResult(outcome, 'E32'))
                self.assertEqual(without_info.settings_row, 'B10')

    def test_settings_rows_follow_the_wording(self):
        for row in ('E33', 'E34', 'E35', 'E36', 'E37'):
            with self.subTest(row=row):
                self.assertEqual(MoveResult('fictional-move', row).settings_row, 'B11')
        for row in ('I8', 'I17', 'I17b', 'I30', 'I36', 'I37'):
            with self.subTest(row=row):
                self.assertEqual(result_for(BackupRefused(row), str(self.directory)).settings_row, 'B17')
        self.assertEqual(result_for(BackupRefused('I4'), str(self.directory)).settings_row, 'I4')

    def test_verified_origin_reuses_the_existing_pin(self):
        self.host()
        self.information()
        with self.h.open('rb') as host:
            self.assertEqual(split_origin(host.fileno()), _ORIGIN)
        with patch.object(storage, 'read_host_header', side_effect=AssertionError('H reopened')):
            result = result_for('moved', str(self.directory), host_origin=_ORIGIN)
        self.assertEqual(result, MoveResult('moved', 'E17', _BACKUP, _STAMP))

    def test_invalid_or_mismatched_information_yields_no_details(self):
        self.host()
        invalid = (dict(origin=124), dict(version=True), dict(backup='../' + _BACKUP),
                   dict(backup='20260230T140506Z-pre-move-deadbeef'),
                   dict(backup=_BACKUP + '/' + 'fictional'), dict(padding='z' * 1024))
        for changes in invalid:
            with self.subTest(changes=tuple(changes)):
                self.information(**changes)
                self.assertEqual(result_for('moved', str(self.directory)), MoveResult('moved', 'E17'))
        self.write(self.info, b'{"version":1,"version":1}')
        self.assertEqual(result_for('moved', str(self.directory)), MoveResult('moved', 'E17'))

    def test_info_is_ignored_if_h_is_not_split_or_origin_does_not_match(self):
        self.information()
        for state, origin in (('prepared', _ORIGIN), ('split', _ORIGIN + 1)):
            with self.subTest(state=state, origin=origin):
                self.host(state, origin=origin)
                self.assertEqual(result_for('layout_unplaced', str(self.directory)),
                                 MoveResult('layout_unplaced', 'E38'))
        self.write(self.h, b'fictional broken header')
        self.assertEqual(result_for('layout_unplaced', str(self.directory)), MoveResult('layout_unplaced', 'E38'))


if __name__ == '__main__':
    unittest.main()
