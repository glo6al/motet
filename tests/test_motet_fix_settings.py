"""Code-folder settings use fictional New chat identities, never HTTP paths."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from motet_fix_settings import Config, SettingsError
from new_chat_inventory import KnownFolderInventory, public_folder
from new_chat_types import NewChatError
from motet_fix_store import Store
import private_storage


class MemoryStore:
    def __init__(self):
        self.values = {}
    def setting(self, key, default=None):
        return copy.deepcopy(self.values.get(key, default))
    def save_setting(self, key, value):
        self.values[key] = copy.deepcopy(value)


class GitFailure(ValueError):
    def __init__(self, code):
        super().__init__('An unsafe transport sentence must not be displayed.')
        self.code = code


class FakeGit:
    def __init__(self):
        self.failure, self.words, self.checked, self.loaded = None, ['Orbit'], [], []
    def validate_folder(self, path):
        self.checked.append(path)
        if self.failure:
            raise GitFailure('no_dev' if self.failure == 'unreachable' else self.failure)
        return {'folder': path, 'U': 'fictional-origin', 'D': 'a' * 40}
    def bind(self, path):
        return {'U': 'fictional-origin'}
    def _ls_dev(self, binding):
        if self.failure == 'unreachable':
            raise GitFailure('repository')
        return None if self.failure == 'no_dev' else 'a' * 40
    def names(self, path):
        self.loaded.append(path)
        return list(self.words)


class NewChatFolders:
    enabled, demo, closing = True, False, False
    def __init__(self, inventory, registered):
        self.inventory, self.registered = inventory, registered
    def _guard(self):
        if not self.enabled or self.demo or self.closing:
            raise NewChatError('unavailable', 'Unavailable.')
    def _registered_folders(self):
        return self.registered
    def context(self):
        return {'folders': [public_folder(folder) for folder in self.inventory.refresh(self.registered)]}


class CodeFolderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        home = self.root / 'fictional-home'; home.mkdir()
        self.project = self.root / 'example-project'; self.project.mkdir()
        (self.project / 'src').mkdir()
        (self.project / 'src' / 'server.py').write_text('# Fictional source marker.\n')
        inventory = KnownFolderInventory(lambda: (), b'fictional-key-for-folder-identities', home=str(home))
        frozen = inventory.register(str(self.project))
        self.choice = {'folderId': frozen.id, 'folderRevision': frozen.revision}
        self.store, self.git = MemoryStore(), FakeGit()
        self.new_chat = NewChatFolders(inventory, [frozen])
        self.now = 0.0
        self.config = Config(self.store, self.new_chat, self.git, clock=lambda: self.now)

    def test_choice_persists_only_the_verified_selection_and_none_clears(self):
        result = self.config.choose(self.choice)
        self.assertEqual(self.store.values, {'code_folder': self.choice})
        self.assertEqual(self.config.folder(), str(self.project))
        self.assertEqual(result['selection']['folderId'], self.choice['folderId'])
        self.assertEqual(result['selection']['label'], self.project.name)
        self.assertIsNone(result['error'])
        self.assertEqual(result['folders'][0]['id'], self.choice['folderId'])
        self.config.choose({'folderId': None})
        self.assertEqual(self.store.values, {'code_folder': None})
        self.assertIsNone(self.config.folder())
        self.assertIsNone(self.config.status()['selection'])

    def test_arbitrary_paths_and_stale_revisions_never_become_settings(self):
        for data in ({'path': str(self.project)}, {'folderId': None, 'folderRevision': 'a' * 64},
                     {'folderId': self.choice['folderId'], 'folderRevision': '0' * 64},
                     {**self.choice, 'path': str(self.project)}, [], {'folderId': 1}):
            with self.subTest(data_type=type(data).__name__), self.assertRaises(SettingsError):
                self.config.choose(data)
            self.assertEqual(self.store.values, {})
        self.assertEqual(self.git.checked, [])

    def test_label_reads_only_saved_folder_identities_without_git_or_status_checks(self):
        with patch.object(self.config, 'status', side_effect=AssertionError('Label lookup must not read status')), \
             patch.object(self.config, '_check', side_effect=AssertionError('Label lookup must not check Git')):
            self.assertEqual(self.config.label(), 'none chosen')
            self.store.save_setting('code_folder', self.choice)
            self.assertEqual(self.config.label(), self.project.name)
            self.assertNotEqual(self.config.label(), str(self.project))
            self.store.save_setting('code_folder', dict(self.choice, folderRevision='0' * 64))
            self.assertEqual(self.config.label(), 'none chosen')
            self.store.save_setting('code_folder', {'path': str(self.project)})
            self.assertEqual(self.config.label(), 'none chosen')
        self.assertEqual(self.git.checked, [])
        self.assertEqual(self.git.loaded, [])

    def test_replaced_folder_cannot_redirect_a_saved_selection(self):
        self.config.choose(self.choice)
        self.project.rename(self.root / 'old-project')
        self.project.mkdir()
        self.assertIsNone(self.config.folder())
        row = self.config.status()
        self.assertIsNone(row['selection'])
        self.assertEqual(row['error']['code'], 'folder_changed')
        self.assertEqual(self.git.checked, [str(self.project)], 'Stale identity must not reuse or refresh Git validation')

    def test_failing_check_is_shown_on_the_chosen_row_and_gates_reports(self):
        self.git.failure = 'no_dev'
        row = self.config.choose(self.choice)
        self.assertEqual(row['selection']['folderId'], self.choice['folderId'])
        self.assertEqual(row['error'], {'code': 'no_dev', 'message': 'No dev branch at its origin.'})
        self.assertIsNone(self.config.folder())
        self.assertEqual(len(self.git.checked), 1)
        self.git.failure = None
        self.assertIsNone(self.config.folder(), 'The report gate never retries a failed check')
        self.now += 15
        self.assertIsNone(self.config.status()['error'])
        self.assertEqual(self.config.folder(), str(self.project))
        self.assertEqual(len(self.git.checked), 2)

    def test_validation_is_lazy_after_restart_not_networking_on_every_poll(self):
        self.config.choose(self.choice)
        reloaded = Config(self.store, self.new_chat, self.git, clock=lambda: self.now)
        self.assertEqual(len(self.git.checked), 1)
        self.assertIsNone(reloaded.folder(), 'Cold gate must wait for an explicit status check')
        self.assertEqual(len(self.git.checked), 1)
        self.assertIsNone(reloaded.status()['error'])
        for _ in range(3):
            self.assertEqual(reloaded.folder(), str(self.project))
            self.assertIsNone(reloaded.status()['error'])
        self.assertEqual(len(self.git.checked), 2)

    def test_offline_start_recovers_without_choosing_the_folder_again(self):
        self.store.save_setting('code_folder', self.choice)
        self.git.failure = 'unreachable'
        self.assertEqual(self.config.status()['error']['code'], 'origin_unreachable')
        self.assertIsNone(self.config.folder())
        self.assertEqual(len(self.git.checked), 1)
        self.git.failure = None
        self.now = 14.0
        self.assertEqual(self.config.status()['error']['code'], 'origin_unreachable')
        self.assertIsNone(self.config.folder())
        self.assertEqual(len(self.git.checked), 1)
        self.now = 15.0
        self.assertIsNone(self.config.folder(), 'Expiry cannot cause a read on the report path')
        self.assertEqual(len(self.git.checked), 1)
        self.assertIsNone(self.config.status()['error'])
        self.assertEqual(self.config.folder(), str(self.project))
        self.assertEqual(len(self.git.checked), 2)

    def test_offline_recovery_restores_report_visibility_and_admission(self):
        self.config.choose(self.choice)
        state = self.root / 'private-state'
        private_storage.make_private_folder(str(state))
        reports = Store(state / 'reports.sqlite3', code_folder=self.config.folder)
        self.addCleanup(reports.close)
        fields = {'what': 'A fictional button fails.', 'steps': 'Press the sample button.', 'area': 'Stage'}
        saved = reports.admit_owner('fictional-existing', fields, version='0.0.0')['report']
        restarted = Config(self.store, self.new_chat, self.git, clock=lambda: self.now)
        reports.code_folder = restarted.folder
        self.git.failure = 'unreachable'
        self.assertEqual(restarted.status()['error']['code'], 'origin_unreachable')
        self.assertEqual(reports.list_reports(), [])
        self.assertEqual(reports.admit_owner('fictional-new', fields, version='0.0.0')['status'], 'disabled')
        self.git.failure = None
        self.now = 15.0
        self.assertIsNone(restarted.status()['error'])
        self.assertEqual([r['id'] for r in reports.list_reports()], [saved['id']])
        self.assertIsNotNone(reports.admit_owner('fictional-new', fields, version='0.0.0')['report'])
        self.assertEqual(len(reports.list_reports()), 2)
        self.assertEqual(self.store.values, {'code_folder': self.choice})

    def test_last_success_keeps_reports_visible_and_admits_reports_while_offline(self):
        self.config.choose(self.choice)
        state = self.root / 'private-state'
        private_storage.make_private_folder(str(state))
        reports = Store(state / 'reports.sqlite3', code_folder=self.config.folder)
        self.addCleanup(reports.close)
        fields = {'what': 'A fictional button fails.', 'steps': 'Press the sample button.', 'area': 'Stage'}
        saved = reports.admit_owner('fictional-existing', fields, version='0.0.0')['report']
        self.git.failure = 'unreachable'
        self.now = 60.0
        with patch.object(self.git, 'validate_folder', side_effect=AssertionError('Network during gate')), \
                patch.object(self.git, 'names', side_effect=AssertionError('Names read during gate')):
            self.assertEqual(self.config.folder(), str(self.project))
        row = self.config.status()
        self.assertEqual(row['error'], {'code': 'origin_unreachable', 'message': "Couldn't reach its origin."})
        self.assertEqual(self.config.folder(), str(self.project))
        self.assertEqual([r['id'] for r in reports.list_reports()], [saved['id']])
        self.assertIsNotNone(reports.admit_owner('fictional-new', fields, version='0.0.0')['report'])
        self.assertEqual(len(self.git.checked), 2)
        for instant in (75.0, 90.0):
            self.now = instant
            self.assertEqual(self.config.status()['error']['code'], 'origin_unreachable')
            self.assertEqual(self.config.folder(), str(self.project))
            self.assertEqual(len(reports.list_reports()), 2)
        self.assertEqual(len(self.git.checked), 4)
        self.git.failure = None
        self.now = 105.0
        self.assertIsNone(self.config.status()['error'])
        self.assertEqual(self.config.folder(), str(self.project))

    def test_definite_failure_revokes_a_previous_success(self):
        for code in ('not_worktree', 'no_origin', 'no_dev', 'no_server', 'privacy_list'):
            with self.subTest(code=code):
                self.git.failure = None
                self.config.choose(self.choice)
                self.assertEqual(self.config.folder(), str(self.project))
                self.git.failure = code
                self.now += 60
                self.assertEqual(self.config.status()['error']['code'], code)
                self.assertIsNone(self.config.folder())
                self.now += 15
                self.assertEqual(self.config.status()['error']['code'], code)
                self.assertIsNone(self.config.folder(), 'A genuinely wrong folder must remain unavailable')

    def test_offline_recheck_still_revokes_missing_source_or_unreadable_private_list(self):
        self.config.choose(self.choice)
        self.git.failure = 'unreachable'
        self.now = 60.0
        marker = self.project / 'src' / 'server.py'
        marker.unlink()
        self.assertEqual(self.config.status()['error']['code'], 'no_server')
        self.assertIsNone(self.config.folder())
        marker.write_text('# Fictional source marker.\n')
        self.git.failure = None
        self.config.choose(self.choice)
        self.git.failure = 'unreachable'
        self.now += 60
        with patch.object(self.git, 'names', side_effect=GitFailure('privacy_list')):
            self.assertEqual(self.config.status()['error']['code'], 'privacy_list')
        self.assertIsNone(self.config.folder())

    def _status_thread(self):
        results, errors = [], []
        def work():
            try:
                results.append(self.config.status())
            except BaseException as exc:
                errors.append(exc)
        thread = threading.Thread(target=work)
        thread.start()
        return thread, results, errors

    def test_last_success_stays_usable_during_a_recheck(self):
        self.config.choose(self.choice)
        self.now = 60.0
        entered, release = threading.Event(), threading.Event()
        def checking(path):
            entered.set()
            if not release.wait(20):
                raise AssertionError('Fictional recheck was never released')
            return {'folder': path, 'U': 'fictional-origin', 'D': 'a' * 40}
        with patch.object(self.git, 'validate_folder', side_effect=checking):
            thread, results, errors = self._status_thread()
            try:
                self.assertTrue(entered.wait(20), 'Recheck did not reach its gate')
                self.assertEqual(self.config.folder(), str(self.project))
                self.assertIsNone(self.config.status()['error'])
                self.assertEqual(self.config.folder(), str(self.project))
            finally:
                release.set(); thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNone(results[0]['error'])
        self.assertEqual(self.config.folder(), str(self.project))

    def test_late_success_cannot_overwrite_a_newer_definite_failure(self):
        self.config.choose(self.choice)
        self.now = 60.0
        entered, release = threading.Event(), threading.Event()
        calls = []
        def checking(path):
            calls.append(path)
            if len(calls) == 1:
                entered.set()
                if not release.wait(20):
                    raise AssertionError('Fictional old check was never released')
                return {'folder': path, 'U': 'fictional-origin', 'D': 'a' * 40}
            raise GitFailure('not_worktree')
        with patch.object(self.git, 'validate_folder', side_effect=checking):
            thread, results, errors = self._status_thread()
            try:
                self.assertTrue(entered.wait(20), 'Old check did not reach its gate')
                self.assertEqual(self.config.choose(self.choice)['error']['code'], 'not_worktree')
                self.assertIsNone(self.config.folder())
            finally:
                release.set(); thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results[0]['error'],
                         {'code': 'not_worktree', 'message': 'This folder is not a Git work tree.'})
        self.assertIsNone(self.config.folder())

    def test_uncached_report_gate_never_runs_git_or_reads_private_names(self):
        self.store.save_setting('code_folder', self.choice)
        with patch.object(self.git, 'validate_folder', side_effect=AssertionError('Network during gate')), \
                patch.object(self.git, 'names', side_effect=AssertionError('Names read during gate')):
            self.assertIsNone(self.config.folder())
            self.assertIsNone(self.config.folder())
        self.assertEqual(self.git.checked, [])
        self.assertEqual(self.git.loaded, [])
        self.assertIsNone(self.config.status()['error'])
        self.assertEqual(self.config.folder(), str(self.project))
        self.assertEqual(self.git.checked, [str(self.project)])
        self.assertEqual(self.git.loaded, [str(self.project)])

    def test_names_are_loaded_from_the_current_choice_and_rechecked_each_time(self):
        self.config.choose(self.choice)
        self.assertEqual(self.config.private_names(str(self.project)), ['Orbit'])
        self.git.words = ['Beacon']
        self.assertEqual(self.config.private_names(str(self.project)), ['Beacon'])
        self.assertEqual(self.git.loaded, [str(self.project)] * 3)
        with self.assertRaises(SettingsError):
            self.config.private_names(str(self.root / 'other-project'))
        self.config.choose({'folderId': None})
        with self.assertRaises(SettingsError):
            self.config.private_names(str(self.project))

    def test_bad_names_list_is_a_failing_check_and_keeps_gate_closed(self):
        with patch.object(self.git, 'names', side_effect=GitFailure('privacy_list')):
            row = self.config.choose(self.choice)
            self.assertEqual(row['error']['code'], 'privacy_list')
            self.assertIsNone(self.config.folder())
        self.assertNotIn('transport', json.dumps(row))

    def test_disabled_demo_or_closing_new_chat_does_not_read_its_inventory(self):
        self.config.choose(self.choice)
        for attr, value in (('enabled', False), ('demo', True), ('closing', True)):
            with self.subTest(attr=attr), patch.object(self.new_chat, attr, value), \
                    patch.object(self.new_chat.inventory, 'get', side_effect=AssertionError('Native read')), \
                    patch.object(self.new_chat, 'context', side_effect=AssertionError('Native read')):
                self.assertIsNone(self.config.folder())
                self.assertEqual(self.config.status()['folders'], [])
                with self.assertRaises(SettingsError): self.config.choose(self.choice)

    def test_damaged_or_unreadable_setting_does_not_break_reporting_gate(self):
        self.store.values['code_folder'] = {'path': 'a private pathname'}
        self.assertIsNone(self.config.folder())
        row = self.config.status()
        self.assertEqual(row['error']['code'], 'folder_changed')
        self.assertNotIn('private pathname', json.dumps(row))
        with patch.object(self.store, 'setting', side_effect=OSError('a private pathname')):
            self.assertIsNone(self.config.folder())
            self.assertEqual(self.config.status()['error']['code'], 'folder_check_failed')

    def test_unknown_git_failure_is_fixed_text_and_none_needs_no_new_chat(self):
        self.git.failure = 'unexpected-private-value'
        row = self.config.choose(self.choice)
        self.assertEqual(row['error'], {'code': 'folder_check_failed', 'message': 'The code folder could not be checked.'})
        self.assertIsNone(self.config.folder(), 'An uncertain cold check is not a success')
        self.git.failure = None
        self.config.choose(self.choice)
        self.git.failure = 'unexpected-private-value'
        self.now += 60
        self.assertEqual(self.config.status()['error']['code'], 'folder_check_failed')
        self.assertEqual(self.config.folder(), str(self.project),
                         'An uncertain result cannot revoke the last success')
        none = Config(self.store, None, self.git)
        self.assertIsNone(none.choose({'folderId': None})['selection'])
        self.assertIsNone(none.folder())


if __name__ == '__main__': unittest.main()
