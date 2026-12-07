"""Code-folder settings use fictional New chat identities, never HTTP paths."""
import copy
import json
from pathlib import Path
import sys
import tempfile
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
            raise GitFailure(self.failure)
        return {'folder': path, 'U': 'fictional-origin', 'D': 'a' * 40}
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
        self.git.failure = 'no_dev'
        self.assertEqual(self.config.status()['error']['code'], 'no_dev')
        self.assertIsNone(self.config.folder())
        self.assertEqual(len(self.git.checked), 1)
        self.git.failure = None
        self.now = 14.0
        self.assertEqual(self.config.status()['error']['code'], 'no_dev')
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
        self.git.failure = 'no_dev'
        self.assertEqual(restarted.status()['error']['code'], 'no_dev')
        self.assertEqual(reports.list_reports(), [])
        self.assertEqual(reports.admit_owner('fictional-new', fields, version='0.0.0')['status'], 'disabled')
        self.git.failure = None
        self.now = 15.0
        self.assertIsNone(restarted.status()['error'])
        self.assertEqual([r['id'] for r in reports.list_reports()], [saved['id']])
        self.assertIsNotNone(reports.admit_owner('fictional-new', fields, version='0.0.0')['report'])
        self.assertEqual(len(reports.list_reports()), 2)
        self.assertEqual(self.store.values, {'code_folder': self.choice})

    def test_stale_success_keeps_reports_off_until_it_is_rechecked(self):
        self.config.choose(self.choice)
        self.git.failure = 'not_worktree'
        self.now = 59.0
        self.assertEqual(self.config.folder(), str(self.project))
        self.assertEqual(len(self.git.checked), 1)
        self.now = 60.0
        with patch.object(self.git, 'validate_folder', side_effect=AssertionError('Network during gate')), \
                patch.object(self.git, 'names', side_effect=AssertionError('Names read during gate')):
            self.assertIsNone(self.config.folder())
        row = self.config.status()
        self.assertEqual(row['error']['code'], 'not_worktree')
        self.assertIsNone(self.config.folder())
        self.assertEqual(len(self.git.checked), 2)
        for instant in (75.0, 90.0):
            self.now = instant
            self.assertEqual(self.config.status()['error']['code'], 'not_worktree')
            self.assertIsNone(self.config.folder(), 'A genuinely wrong folder must remain unavailable')
        self.assertEqual(len(self.git.checked), 4)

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
        none = Config(self.store, None, self.git)
        self.assertIsNone(none.choose({'folderId': None})['selection'])
        self.assertIsNone(none.folder())


if __name__ == '__main__': unittest.main()
