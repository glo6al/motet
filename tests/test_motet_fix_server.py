"""Optional startup and the real settings/report-store integration, fictional only."""
from contextlib import ExitStack
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_fix_agents
import motet_fix_control
import motet_fix_git
import motet_fix_settings
from motet_fix_store import Store
import motet_fix_reporting
import officer_prompt
import private_storage
import server


class SettingStoreIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / 'fictional-private'
        private_storage.make_private_folder(str(self.state))
        self.store = Store(self.state / 'reports.sqlite3'); self.addCleanup(self.store.close)
        self.folder = SimpleNamespace(id='a'*64, revision='b'*64, path=str(self.state), label='Fictional project')
        row = dict(id=self.folder.id, revision=self.folder.revision, displayPath=self.folder.path, label=self.folder.label)
        self.chat = SimpleNamespace(enabled=True, demo=False, closing=False,
            inventory=SimpleNamespace(get=Mock(return_value=self.folder)),
            _registered_folders=lambda: [], _guard=lambda: None, context=lambda: {'folders': [row]})
        self.git = SimpleNamespace(validate_folder=Mock(), names=Mock(return_value=[]))
        self.config = motet_fix_settings.Config(self.store, self.chat, self.git)
        self.store.code_folder = self.config.folder

    def test_real_setting_read_is_reentrant_inside_admission_without_git(self):
        self.config.choose({'folderId': self.folder.id, 'folderRevision': self.folder.revision})
        self.git.validate_folder.reset_mock(); self.git.names.reset_mock()
        fault = dict(exception='ValueError', label='POST /ask', outside_frames=False,
                     frames=[dict(file='src/example.py', function='example', line=1)])
        first = self.store.record_fault(fault, version='0.0.0')
        result = self.store.admit_owner('fictional-answer', dict(what='A button fails.', steps='Press it.', area='Stage'), version='0.0.0')
        self.assertEqual(first['count'], 1); self.assertEqual(result['status'], 'admitted')
        self.assertEqual(len(self.store.list_reports()), 2)
        self.git.validate_folder.assert_not_called(); self.git.names.assert_not_called()
        self.config.choose({'folderId': None})
        self.assertEqual(self.store.list_reports(), [])
        self.assertEqual(len(self.store.records()), 2)

    def test_cold_restored_choice_does_not_block_answer_capture_on_git(self):
        self.store.save_setting('code_folder', {'folderId': self.folder.id, 'folderRevision': self.folder.revision})
        self.assertIsNone(self.config.folder())
        self.git.validate_folder.assert_not_called(); self.git.names.assert_not_called()
        self.config.status()
        self.assertEqual(self.config.folder(), self.folder.path)
        self.assertEqual(self.git.validate_folder.call_count, 1)


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / 'fictional-home'
        private_storage.make_private_folder(str(self.home))
        private_storage.make_private_folder(str(self.home / '.live-room'))
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(server, HOME=str(self.home), FIX_SERVICE=None,
            FIX_NOTICE='', FIX_LABELS={}, NEW_CHAT=None, CLAUDE_MANAGED=None, ENGINES=None))

    def test_optional_startup_starts_no_agent_and_keeps_no_folder_default(self):
        backend = Mock(); config = Mock(); config.folder.return_value = None
        config.status.return_value = {'selection': None, 'folders': [], 'error': None}
        agents = Mock()
        with patch.object(motet_fix_git, 'GitBackend', return_value=backend), \
                patch.object(motet_fix_settings, 'Config', return_value=config), \
                patch.object(motet_fix_agents, 'Agents', return_value=agents):
            server.start_officer_fixes()
        service = server.FIX_SERVICE
        self.assertIsInstance(service, motet_fix_control.Service)
        try:
            self.assertIsNone(service.capture('fictional-answer'))
            self.assertEqual(service.store.records(), [])
            agents.register.assert_not_called(); agents.open.assert_not_called()
            agents.review.assert_not_called(); backend.push.assert_not_called()
        finally:
            service.close(); service.store.close()

    def test_missing_git_does_not_suspend_ordinary_answers_or_active_self(self):
        sentinel = object()
        with patch.object(server, 'SELF_SERVICE', sentinel), \
                patch.object(motet_fix_git, 'GitBackend', side_effect=motet_fix_git.GitError()):
            server.start_officer_fixes()
            self.assertIsNone(server.FIX_SERVICE)
            self.assertIs(server.SELF_SERVICE, sentinel)
            self.assertIn('ordinary answers remain available', server.FIX_NOTICE)
        # A failed optional startup closed its private report descriptor.
        store = Store(self.home / '.live-room' / 'fix-reports.sqlite3'); store.close()

    def test_report_tool_does_not_grant_fix_merge_or_dismiss_authority(self):
        service = Mock()
        bundle = SimpleNamespace(skills=(), active=False)
        names = {tool['name'] for tool in officer_prompt.tools_for(bundle, report_bug=True)}
        self.assertIn('report_bug', names)
        self.assertTrue(names.isdisjoint({'fix', 'fix_it', 'merge', 'dismiss', 'merge_fix'}))
        with patch.object(server, 'FIX_SERVICE', service):
            for name in ('fix_it', 'merge_fix', 'dismiss_fix'):
                result = server.officer_tool(name, {'id': '12345678', 'commit': 'a'*40}, [])
                self.assertIn('error', result)
        service.fix.assert_not_called(); service.merge.assert_not_called(); service.dismiss.assert_not_called()

    def test_stage_alias_survives_eviction_at_the_dictionary_lookup_boundary(self):
        aid = 'c:' + '1'*36
        class EvictAtContains(dict):
            def __contains__(self, key):
                present = super().__contains__(key)
                self.pop(key, None)
                return present
        agents = EvictAtContains({aid: {'name': 'Native title'}})
        with patch.multiple(server, AGENTS=agents, FIX_LABELS={aid: 'Fix: 12345678'},
                            LOG=[], BASE=0), patch.object(server, 'touch_link'), patch.object(server, 'remember_name'):
            server.emit(aid, 'status', False, name='Native title')
            self.assertEqual(server.LOG[-1]['name'], 'Fix: 12345678')

    def test_stage_labels_use_a_cached_snapshot_without_storage_under_observer(self):
        service = Mock(); service.labels.return_value = {'c:' + '1'*36: 'Fix: 12345678'}
        with patch.object(server, 'FIX_SERVICE', service):
            server.refresh_fix_labels()
            self.assertEqual(server.FIX_LABELS, service.labels.return_value)
        # The actual service cache getter does not query the store.
        value = object.__new__(motet_fix_control.Service)
        import threading
        value.lock = threading.RLock(); value.label_cache = {'x:fictional': 'Review: 12345678'}
        self.assertEqual(value.labels(), value.label_cache)


if __name__ == '__main__': unittest.main()
