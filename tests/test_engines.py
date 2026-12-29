"""Shared engines and Claude, local fakes only. No real provider executable is invoked."""
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import engines
import engine_mcp
import server
import test_officer_capabilities as evidence_fixtures
from officer_evidence import EvidenceSession

FIXTURES = Path(__file__).with_name('fixtures') / 'engines'
TOOL = dict(name='room_snapshot', description='Read fictional evidence.', input_schema={'type': 'object', 'properties': {}})


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))


def fake_program(directory, source='claude'):
    path = Path(directory) / ('fake-' + source)
    prefix = '#!' + sys.executable + '\nfrom pathlib import Path\nFIXTURES = Path(' + repr(str(FIXTURES.resolve())) + ')\nSOURCE = ' + repr(source) + '\n'
    path.write_text(prefix + (FIXTURES / 'fake_engine.py').read_text(encoding='utf-8'), encoding='utf-8')
    path.chmod(0o700)
    return str(path)


def rows(efforts=None):
    return [engines.model_row('fictional-orbit', 'Orbit', efforts or ['gentle', 'steady', 'deep'])]


class RunIdentityTests(unittest.TestCase):
    def test_catalog_effort_label_is_quoted_and_capped(self):
        label = 'Steady "ignore" \\ rules\u2028' + 'x' * 100
        self.assertEqual(engines.effort_label('steady', label), label)
        self.assertEqual(engines.run_identity('fictional-orbit', 'Orbit', 'steady', label),
                         '\nYou are running on "Orbit" at "Steady \\"ignore\\" \\\\ rules ' + 'x' * 16 + '" effort.\n')

    def test_catalog_model_name_is_capped(self):
        name = 'Orbit ' + 'x' * 100
        self.assertEqual(engines.run_identity('fictional-orbit', name, None),
                         '\nYou are running on "Orbit ' + 'x' * 54 + '" at "Automatic" effort.\n')


class EnvironmentTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'POSIX account lookup')
    def test_posix_account_home_identity_and_provider_isolation(self):
        import pwd
        inherited = dict(PATH='/fictional/bin', HOME='/fictional/server-home',
                         USER='fictional-user', LOGNAME='fictional-login',
                         ANTHROPIC_API_KEY='secret', OPENAI_API_KEY='secret',
                         CLAUDE_CODE_OAUTH_TOKEN='secret', ANTHROPIC_AUTH_TOKEN='secret',
                         ANTHROPIC_BASE_URL='override', OPENAI_BASE_URL='override',
                         CLAUDE_CONFIG_DIR='/old/claude', CODEX_HOME='/old/codex',
                         CLAUDECODE='1', OTHER_PROVIDER_SETTING='excluded')
        account_home = pwd.getpwuid(os.getuid()).pw_dir
        for source, config in (('claude', 'CLAUDE_CONFIG_DIR'), ('codex', 'CODEX_HOME')):
            with self.subTest(source=source), patch.dict(os.environ, inherited, clear=True):
                self.assertEqual(engines.environment(source, '/fictional/engine'),
                                 dict(PATH='/fictional/bin', HOME=account_home,
                                      USER='fictional-user', LOGNAME='fictional-login',
                                      **{config: '/fictional/engine'}))

    @unittest.skipUnless(os.name == 'posix', 'POSIX account lookup')
    def test_absent_identity_variables_stay_absent(self):
        import pwd
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(engines.environment('claude', '/fictional/engine'),
                             dict(HOME=pwd.getpwuid(os.getuid()).pw_dir,
                                  CLAUDE_CONFIG_DIR='/fictional/engine'))

    @unittest.skipUnless(os.name == 'posix', 'POSIX account lookup')
    def test_missing_account_uses_inherited_home(self):
        for source in ('claude', 'codex'):
            with self.subTest(source=source), patch('pwd.getpwuid', side_effect=KeyError), \
                 patch.dict(os.environ, {'HOME': '/fictional/inherited'}, clear=True):
                self.assertEqual(engines.environment(source, '/fictional/engine')['HOME'],
                                 '/fictional/inherited')

    @unittest.skipUnless(os.name == 'posix', 'POSIX account lookup')
    def test_missing_account_without_home_fails_cleanly(self):
        for inherited in ({}, {'HOME': ''}):
            with self.subTest(inherited=inherited), patch('pwd.getpwuid', side_effect=KeyError), \
                 patch.dict(os.environ, inherited, clear=True), self.assertRaises(engines.EngineFailure) as raised:
                engines.environment('claude', '/fictional/engine')
            self.assertEqual(raised.exception.code, 'signed_out')

    def test_windows_environment_unchanged(self):
        inherited = dict(HOME='/fictional/server-home', USERPROFILE='/fictional/profile',
                         USER='excluded', LOGNAME='excluded', OPENAI_API_KEY='excluded')
        with patch.dict(os.environ, inherited, clear=True), patch.object(engines.os, 'name', 'nt'):
            self.assertEqual(engines.environment('codex', '/fictional/engine'),
                             dict(HOME='/fictional/server-home', USERPROFILE='/fictional/profile',
                                  CODEX_HOME='/fictional/engine'))


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.provider = Mock()
        self.provider.unsupported_flags = []
        self.provider.catalog.return_value = rows()
        self.now = 1000
        self.catalog = engines.Catalog({'claude': self.provider}, lambda: rows(), clock=lambda: self.now)
        self.saved = []

    def choose(self, effort='steady'):
        return self.catalog.select('claude', 'fictional-orbit', effort, self.saved.append)

    def test_fixture_parsers_resolve_ids_deduplicate_and_keep_all_efforts(self):
        raw = fixture('claude-init.json')
        parsed = engines.parse_claude(raw)
        self.assertEqual(len(parsed), len({r['resolvedModel'] for r in raw['models']}))
        self.assertEqual({r['id'] for r in parsed}, {r['resolvedModel'] for r in raw['models']})
        for r in raw['models']:
            self.assertEqual(next(m for m in parsed if m['id'] == r['resolvedModel'])['efforts'], r.get('supportedEffortLevels', []))
        codex = fixture('appserver-models.json')
        codex['data'].append(dict(codex['data'][0], model='fictional-hidden', hidden=True))
        self.assertNotIn('fictional-hidden', {r['id'] for r in engines.parse_codex(codex)})
        self.assertEqual(engines.parse_codex(codex)[0]['efforts'], [e['reasoningEffort'] for e in codex['data'][0]['supportedReasoningEfforts']])

    def test_codex_catalog_preserves_the_live_default_for_fix_reviews(self):
        payload = fixture('appserver-models.json')
        expected = {item['model']: item.get('isDefault') is True for item in payload['data'] if item.get('hidden') is False}
        self.assertEqual({row['id']: row['is_default'] for row in engines.parse_codex(payload)}, expected)
        self.assertEqual(sum(row['is_default'] for row in engines.parse_codex(payload)), 1)

    def test_live_claude_catalog_prefers_named_entry_at_first_position(self):
        path = Path(__file__).resolve().parents[2] / 'engines-s2-inputs' / 'claude-init.json'
        if not path.exists():
            self.skipTest('Owner initialize fixture is supplied separately')
        raw = json.loads(path.read_text(encoding='utf-8'))
        items = raw['models']
        default = next(item for item in items if item['value'] == 'default')
        model = default['resolvedModel']
        named = next(item for item in items if item['resolvedModel'] == model and item['value'] != 'default')
        separated = [default, *(item for item in items if item['resolvedModel'] != model), named]
        for models in (items, separated, list(reversed(items))):
            parsed = engines.parse_claude({'models': models})
            self.assertEqual([row['id'] for row in parsed], list(dict.fromkeys(item['resolvedModel'] for item in models)))
            self.assertEqual(next(row for row in parsed if row['id'] == model)['display_name'], named['displayName'])

    def test_new_model_and_withdrawal_without_code_change(self):
        self.catalog.refresh('claude')
        self.provider.catalog.return_value = [engines.model_row('fictional-new', 'New arrival', ['tiny', 'vast'])]
        self.now += engines.TTL
        reading = self.catalog.refresh('claude')
        self.assertEqual([r['id'] for r in reading['models']], ['fictional-new'])
        self.assertEqual(reading['read_at'], self.now)

    def test_selected_removed_stops_without_successor(self):
        self.choose()
        self.provider.catalog.return_value = []
        self.catalog.refresh('claude', force=True)
        self.assertEqual(self.catalog.stops['claude'], dict(state='no_longer_offered', reason_code='model_removed', reason=''))
        self.assertEqual(self.catalog.choice['model'], 'fictional-orbit')
        self.assertFalse(self.catalog.retry('claude'))

    def test_last_good_list_and_time_survive_unreadable_source(self):
        first = self.catalog.refresh('claude')
        self.provider.catalog.side_effect = ValueError('fictional failure')
        failed = self.catalog.refresh('claude', force=True)
        self.assertEqual(failed['models'], first['models'])
        self.assertEqual(failed['read_at'], first['read_at'])
        self.assertEqual(self.catalog.stops['claude']['reason'], "Motet couldn't read the model list")

    def test_fresh_requests_cached_start_and_retry_force_read(self):
        self.catalog.startup()
        count = self.provider.catalog.call_count
        self.catalog.refresh('claude')
        self.assertEqual(self.provider.catalog.call_count, count)
        self.catalog.retry('claude')
        self.assertEqual(self.provider.catalog.call_count, count + 1)
        self.assertEqual(self.provider.check.call_count, 2)

    def test_provider_effort_labels_keep_provider_order(self):
        payload = {'data': [{'hidden': False, 'model': 'fictional', 'displayName': 'Fictional',
            'supportedReasoningEfforts': [{'reasoningEffort': 'z', 'displayName': 'Quick'},
                                          {'reasoningEffort': 'a', 'label': 'Thorough'},
                                          {'reasoningEffort': 'm'}]}]}
        row = engines.parse_codex(payload)[0]
        self.assertEqual(row['efforts'], ['z', 'a', 'm'])
        self.assertEqual(row['effort_labels'], {'z': 'Quick', 'a': 'Thorough', 'm': 'M'})
        self.provider.catalog.return_value = [row]
        self.catalog.refresh('claude')
        self.assertEqual(self.catalog.view()['sources']['claude']['models'][0], row)

    def test_effort_label_spells_ids_and_preserves_provider_label(self):
        self.assertEqual(engines.effort_label('xhigh'), 'Extra High')
        self.assertEqual(engines.effort_label('max'), 'Max')
        self.assertEqual(engines.effort_label('ultra'), 'Ultra')
        self.assertEqual(engines.effort_label('extra_high'), 'Extra High')
        self.assertEqual(engines.effort_label('extra-high'), 'Extra High')
        self.assertEqual(engines.effort_label('extra high'), 'Extra High')
        self.assertEqual(engines.effort_label('xturbo'), 'Extra Turbo')
        self.assertEqual(engines.effort_label('xl'), 'Xl')
        for level in (None, 42, ['high']):
            with self.subTest(level=level):
                self.assertIs(engines.effort_label(level), level)
        self.assertEqual(engines.effort_label('low', 'Provider wording'), 'Provider wording')
        # A label identical to its id has no words of its own: spelled the same live and after a reload.
        self.assertEqual(engines.effort_label('xhigh', 'xhigh'), 'Extra High')
        self.assertEqual(engines.effort_label('xhigh', 'Very high'), 'Very high')

    def test_invalid_provider_effort_labels_fall_back_without_losing_catalog(self):
        payload = {'data': [{'hidden': False, 'model': 'fictional', 'displayName': 'Fictional',
            'defaultReasoningEffort': 'steady',
            'supportedReasoningEfforts': [{'reasoningEffort': 'gentle', 'displayName': 'G' * 200},
                                          {'reasoningEffort': 'steady', 'label': 'S' * 201},
                                          {'reasoningEffort': 'deep', 'label': 'Deep\x7f'},
                                          {'reasoningEffort': 'thorough', 'label': 'Thorough\n'}]}]}
        self.provider.catalog.side_effect = lambda: engines.parse_codex(payload)
        self.catalog.refresh('claude')
        source = self.catalog.view()['sources']['claude']
        self.assertIsNone(source['error'])
        row, = source['models']
        self.assertEqual(row['default_effort'], 'steady')
        self.assertEqual(row['efforts'], ['gentle', 'steady', 'deep', 'thorough'])
        self.assertEqual(row['effort_labels'], dict(gentle='G' * 200, steady='Steady', deep='Deep', thorough='Thorough'))

    def test_cli_effort_labels_are_derived_in_one_place(self):
        def label(level, supplied=None):
            self.assertIsNone(supplied)
            return 'Display ' + level

        with patch.object(engines, 'effort_label', side_effect=label) as derive:
            for parser, name, field in ((engines.parse_claude, 'claude-init.json', 'models'),
                                        (engines.parse_codex, 'appserver-models.json', 'data')):
                derive.reset_mock()
                models = parser({field: fixture(name)[field][:1]})
                offered = [level for row in models for level in row['efforts']]
                self.assertTrue(offered)
                self.assertEqual([call.args for call in derive.call_args_list], [(level, None) for level in offered])
                for row in models:
                    self.assertEqual(row['effort_labels'], {level: 'Display ' + level for level in row['efforts']})

    def test_effort_order_uses_provider_order_not_spelling(self):
        offered = ['z-small', 'm-medium', 'a-large']
        self.assertEqual(engines.effort_order([offered[:2], offered[1:]]), offered)
        row = engines.model_row('fictional-orbit', 'Orbit', [offered[0], offered[2]])
        self.assertEqual(engines.checked_effort(row, offered[1], offered, [row]), offered[0])
        self.assertEqual(engines.checked_effort(row, None, [], [row]), offered[0])

    def test_select_waits_for_startup_catalog_without_holding_state_lock(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def catalog():
            entered.set()
            if not release.wait(2):
                raise AssertionError('startup was not released')
            return rows()
        self.provider.catalog.side_effect = catalog
        startup = threading.Thread(target=self.catalog.startup)
        result = []
        def select():
            try:
                result.append(self.choose())
            except Exception as error:
                result.append(error)
            finally:
                finished.set()
        startup.start()
        chooser = threading.Thread(target=select)
        try:
            self.assertTrue(entered.wait(1))
            chooser.start()
            self.assertFalse(finished.wait(.05))
        finally:
            release.set()
            startup.join(3)
            if chooser.ident is not None:
                chooser.join(3)
        self.assertTrue(finished.is_set())
        self.assertEqual(result, [self.catalog.choice])
        self.assertEqual(self.catalog.choice['model'], 'fictional-orbit')
        self.assertEqual(self.provider.catalog.call_count, 1)

    def test_effort_down_and_up_from_live_order(self):
        self.provider.catalog.return_value = [
            engines.model_row('fictional-orbit', 'Orbit', ['gentle', 'steady', 'deep'], labels={'steady': 'Balanced'})]
        self.choose()
        self.provider.catalog.return_value = [
            engines.model_row('fictional-orbit', 'Orbit', ['gentle', 'deep'], labels={'gentle': 'Quick'})]
        self.now += engines.TTL
        choice, _ = self.catalog.prepare(self.saved.append)
        self.assertEqual(choice['effort'], 'gentle')
        self.assertEqual(choice['effort_label'], 'Quick')
        self.assertEqual(choice['notice'], "Motet used Quick because Orbit doesn't offer Balanced.")
        self.provider.catalog.return_value = rows(['deep'])
        self.now += engines.TTL
        choice, _ = self.catalog.prepare(self.saved.append)
        self.assertEqual(choice['effort'], 'deep')
        self.assertEqual(choice['notice'], "Motet used Deep because Orbit doesn't offer Quick.")

    def test_model_without_effort_omits_it_and_unknown_level_refused(self):
        self.choose()
        self.provider.catalog.return_value = [engines.model_row('fictional-orbit', 'Orbit', [])]
        self.now += engines.TTL
        self.assertIsNone(self.catalog.prepare(self.saved.append)[0]['effort'])
        with self.assertRaises(engines.EngineFailure):
            engines.checked_effort(rows()[0], 'unseen', [], rows())

    def test_order_never_guessed_for_unrelated_or_contradictory_levels(self):
        with self.assertRaises(engines.EngineFailure):
            engines.checked_effort(rows(['new'])[0], 'old', ['old'], rows(['new']))
        with self.assertRaises(engines.EngineFailure):
            engines.effort_order([['one', 'two'], ['two', 'one']])

    def test_allowance_clears_at_reset_once_with_choice_unchanged(self):
        original = self.choose()
        self.provider.check.reset_mock()
        generation = self.catalog.generation
        self.catalog.stop('claude', engines.EngineFailure('allowance', 1100))
        self.assertEqual(self.catalog.view()['sources']['claude']['reset_at'], 1100)
        self.now = 1099.99
        self.assertFalse(self.catalog.retry('claude', automatic=True))
        self.provider.check.assert_not_called()
        with self.assertRaises(engines.EngineFailure):
            self.catalog.prepare(self.saved.append)
        self.now = 1100
        self.assertEqual(self.catalog.prepare(self.saved.append), (original, generation))
        self.assertNotIn('claude', self.catalog.stops)
        self.assertFalse(self.catalog.retry('claude', automatic=True))
        self.assertEqual(self.catalog.choice, original)
        self.assertEqual(self.catalog.allowance_notices['claude'], "Your Claude allowance is back, so I've carried on.")
        self.assertEqual(len(self.saved), 1)

    def test_no_reset_time_requires_explicit_try_again(self):
        self.choose()
        self.catalog.stop('claude', engines.EngineFailure('allowance'))
        self.now += 100000
        self.catalog.refresh('claude', force=True)
        self.assertFalse(self.catalog.retry('claude', automatic=True))
        with self.assertRaises(engines.EngineFailure):
            self.catalog.prepare(self.saved.append)
        self.assertTrue(self.catalog.retry('claude'))
        self.assertNotIn('claude', self.catalog.stops)
        self.assertEqual(self.catalog.allowance_notices, {})

    def test_invalid_reset_times_never_guess_a_deadline(self):
        self.choose()
        self.provider.check.reset_mock()
        for reset in ('4:00 PM', True, float('nan'), float('inf'), {}, []):
            with self.subTest(reset=reset):
                self.catalog.stop('claude', engines.EngineFailure('allowance', reset))
                self.assertFalse(self.catalog.retry('claude', automatic=True))
        self.provider.check.assert_not_called()

    def test_reset_recheck_refusal_replaces_stop_and_deadline(self):
        self.choose()
        self.provider.check.reset_mock()
        self.catalog.stop('claude', engines.EngineFailure('allowance', 1000))
        self.provider.check.side_effect = engines.EngineFailure('allowance', 1200)
        self.assertFalse(self.catalog.retry('claude', automatic=True))
        self.assertEqual(self.catalog.stops['claude']['reset_at'], 1200)
        self.assertEqual(self.catalog.stops['claude']['reason'], engines.reason('claude', 'allowance', 1200))
        self.assertFalse(self.catalog.retry('claude', automatic=True))
        self.provider.check.assert_called_once()
        self.assertEqual(self.catalog.allowance_notices, {})

    def test_reset_never_substitutes_a_model_or_effort(self):
        original = self.choose()
        for reset, (offered, code) in enumerate((([], 'model_removed'), (rows(['gentle', 'deep']), 'effort_unchecked')), 999):
            with self.subTest(code=code):
                self.provider.catalog.return_value = offered
                self.catalog.stop('claude', engines.EngineFailure('allowance', reset))
                self.assertFalse(self.catalog.retry('claude', automatic=True))
                self.assertEqual(self.catalog.stops['claude']['reason_code'], code)
                self.assertEqual(self.catalog.choice, original)
                self.assertEqual(self.catalog.allowance_notices, {})

    def test_every_cant_run_cause_has_stable_code_and_exact_reason(self):
        expected = {'allowance': 'Out of allowance', 'signed_out': 'Signed out of Claude',
                    'not_subscription': 'Not signed in with your subscription', 'binary_missing': "Claude Code isn't installed",
                    'binary_version': 'Claude Code needs updating', 'provider_unavailable': "Claude isn't answering",
                    'timeout': 'Took too long', 'tools_refused': "Motet's tools didn't load",
                    'catalog_unreadable': "Motet couldn't read the model list", 'windows': 'Not on Windows yet', 'model_removed': ''}
        for code, line in expected.items():
            with self.subTest(code=code):
                state = self.catalog.stop('claude', engines.EngineFailure(code))
                self.assertEqual(state['reason_code'], code)
                self.assertEqual(state['reason'], line)
        self.assertEqual(engines.reason('claude', 'allowance', '4:00 PM'), 'Out of allowance')
        for code, line in {'signed_out': 'Signed out of ChatGPT', 'binary_missing': "Codex isn't installed", 'binary_version': 'Codex needs updating', 'provider_unavailable': "ChatGPT isn't answering"}.items():
            self.assertEqual(engines.reason('codex', code), line)

    def test_choice_is_starting_during_probe_and_running_without_a_question(self):
        states = []
        self.provider.check.side_effect = lambda **kwargs: states.append(self.catalog.view()['sources']['claude']['state'])
        self.choose()
        self.provider.check.assert_called_once_with(launch=True)
        self.assertEqual(states, ['starting'])
        self.assertEqual(self.catalog.view()['sources']['claude']['state'], 'running')
        self.catalog.select('api', 'fictional-orbit', 'steady', self.saved.append)
        self.assertEqual(self.catalog.view()['sources']['api']['state'], 'running')

    def test_newer_stop_wins_during_choice_probe(self):
        def check(**kwargs):
            self.catalog.stop('claude', engines.EngineFailure('allowance', 1200))
        self.provider.check.side_effect = check
        self.choose()
        source = self.catalog.view()['sources']['claude']
        self.assertEqual((source['state'], source['reset_at']), ('cant_run', 1200))

    def test_failed_choice_preflight_stops_and_retry_recovers_without_a_question(self):
        self.provider.check.side_effect = engines.EngineFailure('tools_refused')
        choice = self.choose()
        stopped = self.catalog.view()['sources']['claude']
        self.assertEqual((stopped['state'], stopped['reason_code']), ('cant_run', 'tools_refused'))
        self.provider.check.side_effect = None
        self.assertTrue(self.catalog.retry('claude'))
        self.provider.check.assert_called_with(launch=True)
        self.assertEqual(self.catalog.view()['sources']['claude']['state'], 'running')
        self.assertEqual(self.catalog.choice, choice)

    def test_api_catalog_retains_every_effort(self):
        response = dict(data=[dict(id='fictional-orbit', display_name='Orbit', capabilities={'effort': {'supported': True,
                        'gentle': {'supported': True, 'label': 'Gentle'}, 'steady': {'supported': False}, 'deep': {'supported': True}}})], has_more=False)
        with patch.object(server, 'OFFICER_KEY', 'fictional-key'), patch.object(server, 'OFFICER_CATALOG', dict(key='', at=0, models=[])), \
             patch.object(server, 'anthropic_request', return_value=(response, '')):
            row = server.engine_api_catalog()[0]
            self.assertEqual(row['efforts'], ['gentle', 'deep'])
            self.assertEqual(row['effort_labels'], {'gentle': 'Gentle', 'deep': 'Deep'})

    def test_same_or_earlier_reset_cannot_repeat_automatic_attempt(self):
        self.choose()
        self.provider.check.reset_mock()
        for reset in (900, 900, 800, 900):
            self.catalog.stop('claude', engines.EngineFailure('allowance', reset))
            self.catalog.retry('claude', automatic=True)
        self.provider.check.assert_called_once()
        self.assertIn('claude', self.catalog.stops)
        self.assertTrue(self.catalog.retry('claude'))
        self.assertEqual(self.provider.check.call_count, 2)
        self.catalog.stop('claude', engines.EngineFailure('allowance', 901))
        self.assertTrue(self.catalog.retry('claude', automatic=True))
        self.assertEqual(self.provider.check.call_count, 3)

    def test_wrong_catalog_shapes_stop_cleanly(self):
        for parser, field in ((engines.parse_claude, 'models'), (engines.parse_codex, 'data')):
            for payload in ([], None, {field: {}}, {field: [None]}, {field: ['wrong']}, {field: [1]}):
                with self.subTest(parser=parser.__name__, payload=payload):
                    self.provider.catalog.side_effect = lambda: parser(payload)
                    self.assertEqual(self.catalog.refresh('claude', force=True)['error'], 'catalog_unreadable')
        self.provider.catalog.side_effect = None
        self.provider.catalog.return_value = [None]
        self.assertEqual(self.catalog.refresh('claude', force=True)['error'], 'catalog_unreadable')
        with self.assertRaises(ValueError):
            engines.parse_codex({'data': [{'hidden': False, 'supportedReasoningEfforts': [None]}]})

    def test_reset_reason_is_local_bounded_and_drops_bad_epochs(self):
        from datetime import datetime, timedelta
        now = datetime.now().replace(second=0, microsecond=0)
        self.assertEqual(engines.reason('claude', 'allowance', now.timestamp()),
                         'Out of allowance until ' + now.strftime('%I:%M %p').lstrip('0'))
        other = now + timedelta(days=2)
        self.assertEqual(engines.reason('claude', 'allowance', other.timestamp()),
                         'Out of allowance until ' + other.strftime('%b %d, %Y') + ' at ' + other.strftime('%I:%M %p').lstrip('0'))
        for reset in ('x' * 100000, '1764500000', True, -1, 10**400, float('nan'), float('inf'), {}, []):
            self.catalog.stop('claude', engines.EngineFailure('allowance', reset))
            stopped = self.catalog.stops['claude']
            self.assertEqual(stopped['reason'], 'Out of allowance')
            self.assertIsNone(stopped['reset_at'])

    def test_failed_polls_back_off_and_explicit_retry_bypasses_delay(self):
        self.provider.catalog.side_effect = ValueError('bad reply')
        self.catalog.refresh('claude')
        for _ in range(10):
            self.catalog.refresh('claude')
        self.provider.catalog.assert_called_once()
        self.now += engines.POLL_BACKOFF
        self.catalog.refresh('claude')
        self.assertEqual(self.provider.catalog.call_count, 2)
        self.catalog.retry('claude')
        self.assertEqual(self.provider.catalog.call_count, 3)

    def test_slow_checks_leave_view_and_selection_unlocked(self):
        self.choose()
        self.catalog.checked.add('claude')
        self.catalog.refresh('api')
        for operation in ('refresh', 'retry', 'prepare', 'select'):
            with self.subTest(operation=operation):
                entered, finish = threading.Event(), threading.Event()
                errors = []
                def slow(*args, **kwargs):
                    entered.set()
                    if not finish.wait(2):
                        raise AssertionError('probe not released')
                    return rows()
                self.catalog.launch_checked.clear()
                target = self.provider.catalog if operation == 'refresh' else self.provider.check
                target.side_effect = slow
                def run():
                    try:
                        if operation == 'refresh': self.catalog.refresh('claude', force=True)
                        elif operation == 'retry': self.catalog.retry('claude')
                        elif operation == 'select': self.choose()
                        else: self.catalog.prepare(self.saved.append)
                    except engines.EngineFailure as failure:
                        errors.append(failure.code)
                worker = threading.Thread(target=run)
                worker.start()
                try:
                    self.assertTrue(entered.wait(1))
                    viewed = threading.Event()
                    viewer = threading.Thread(target=lambda: (self.catalog.view(), viewed.set()))
                    viewer.start()
                    self.assertTrue(viewed.wait(.5), 'view blocked on subprocess')
                    viewer.join(1)
                    self.catalog.select('api', 'fictional-orbit', 'steady', self.saved.append)
                finally:
                    finish.set(); worker.join(2)
                    target.side_effect = None
                self.assertFalse(worker.is_alive())
                if operation == 'prepare': self.assertEqual(errors, ['superseded'])
                self.assertEqual(self.catalog.choice['source'], 'api')
                self.assertEqual(self.catalog.view()['sources']['api']['state'], 'running')
                self.choose()

    def test_prepare_waits_for_poll_without_stopping_or_locking_view(self):
        self.choose()
        self.catalog.checked.add('claude')
        self.catalog.launch_checked.clear()
        entered, finish, prepared = threading.Event(), threading.Event(), threading.Event()
        errors = []
        def slow():
            entered.set()
            if not finish.wait(2): raise AssertionError('probe not released')
            return rows()
        self.provider.catalog.side_effect = slow
        poll = threading.Thread(target=lambda: self.catalog.refresh('claude', force=True))
        def prepare():
            try:
                self.catalog.prepare(self.saved.append)
                prepared.set()
            except Exception as error:
                errors.append(error)
        poll.start()
        self.assertTrue(entered.wait(1))
        ask = threading.Thread(target=prepare)
        ask.start()
        try:
            self.assertFalse(prepared.wait(.05))
            self.assertTrue(self.catalog.lock.acquire(timeout=.5), 'wait held shared lock')
            self.catalog.lock.release()
        finally:
            finish.set(); poll.join(2); ask.join(2)
        self.assertEqual(errors, [])
        self.assertTrue(prepared.is_set())
        self.assertNotIn('claude', self.catalog.stops)

    def test_retry_cannot_clear_stop_recorded_during_slow_check(self):
        self.choose()
        def check(**kwargs):
            self.catalog.stop('claude', engines.EngineFailure('allowance', 1200))
        self.provider.check.side_effect = check
        self.assertFalse(self.catalog.retry('claude'))
        self.assertEqual(self.catalog.stops['claude']['reset_at'], 1200)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'engine-home'
        self.home.mkdir()
        self.provider = engines.Provider('claude', fake_program(self.tmp.name), str(self.home), data_folder=self.tmp.name)
        self.generation = 1
        self.keys = engines.RunKeys(lambda: self.generation)
        self.choice = dict(model='fictional-orbit', effort='steady')
        self.usage = []

    def run_fake(self, prompt='normal', **kwargs):
        return engines.run_claude(self.provider, self.keys, self.generation, self.choice, 'Fictional system instructions.',
                                 prompt, {'type': 'object'}, [TOOL], lambda n, a: {'ok': True}, port=0,
                                 usage_sink=self.usage.append, **kwargs)

    def test_fake_initialize_control_and_appserver_roundtrip(self):
        self.provider.check(launch=True)
        self.assertEqual(self.provider.catalog(), engines.parse_claude(fixture('claude-init.json')))
        codex = engines.Provider('codex', fake_program(self.tmp.name, 'codex'), str(self.home), data_folder=self.tmp.name)
        codex.check()
        self.assertEqual(codex.catalog(), engines.parse_codex(fixture('appserver-models.json')))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_codex_pagination_uses_initialize_and_live_model_list_only(self):
        item = fixture('appserver-models.json')['data'][0]
        second = dict(item, id='fictional-next', model='fictional-next', displayName='Next')
        replies = iter([{'id': 1, 'result': {}}, {'id': 2, 'result': {'data': [item], 'nextCursor': 'fictional-cursor'}},
                        {'id': 3, 'result': {'data': [second], 'nextCursor': None}}])
        proc = Mock()
        proc.receive.side_effect = lambda: next(replies)
        provider = engines.Provider('codex', fake_program(self.tmp.name, 'codex'), str(self.home), data_folder=self.tmp.name)
        with patch.object(engines, 'Process', return_value=proc) as launch:
            parsed = provider.catalog()
        self.assertEqual(parsed[-1]['id'], 'fictional-next')
        self.assertEqual([c.args[0]['method'] for c in proc.send.call_args_list], ['initialize', 'initialized', 'model/list', 'model/list'])
        self.assertEqual(proc.send.call_args_list[-1].args[0]['params']['cursor'], 'fictional-cursor')
        self.assertNotIn('--bundled', launch.call_args.args[0])
        proc.close.assert_called_once()

    def test_launch_isolated_config_private_deleted_stdin_closed_usage_no_money(self):
        with patch.dict(os.environ, ANTHROPIC_API_KEY='fictional-key', OPENAI_API_KEY='fictional-key',
                        CLAUDE_CODE_OAUTH_TOKEN='fictional-token', ANTHROPIC_AUTH_TOKEN='fictional-token'):
            out = self.run_fake()
        probe = out['launch_probe']
        self.assertEqual(probe['mode'], 0o600)
        self.assertEqual(probe['stdin'], '')
        self.assertEqual(probe['env']['CLAUDE_CONFIG_DIR'], str(self.home))
        for key in ('ANTHROPIC_API_KEY', 'OPENAI_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_AUTH_TOKEN'):
            self.assertNotIn(key, probe['env'])
        self.assertIn('--no-session-persistence', probe['args'])
        self.assertIn('--disable-slash-commands', probe['args'])
        self.assertEqual(probe['args'][probe['args'].index('--permission-prompts') + 1], 'none')
        self.assertIn('--permission-prompts', probe['args'])
        self.assertFalse(Path(probe['config']).exists())
        self.assertFalse(Path(probe['cwd']).exists())
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(self.keys.runs, {})
        self.assertEqual(self.usage[0]['model'], self.choice['model'])
        self.assertNotIn('cost', json.dumps(self.usage).lower())
        self.assertNotIn('usd', json.dumps(self.usage).lower())
        self.assertEqual(self.usage[0]['usage']['input_tokens'], out['usage']['input_tokens'])

    def test_claude_system_file_reports_the_current_model_and_effort(self):
        self.choice.update(display_name='Orbit', effort='steady', effort_label='Steady pace')
        first = self.run_fake()['launch_probe']['system_text']
        self.choice.update(model='fictional-lark', display_name='Lark', effort=None, effort_label=None)
        second = self.run_fake()['launch_probe']['system_text']
        self.assertEqual([line for line in first.splitlines() if line.startswith('You are running on')],
                         ['You are running on "Orbit" at "Steady pace" effort.'])
        self.assertEqual([line for line in second.splitlines() if line.startswith('You are running on')],
                         ['You are running on "Lark" at "Automatic" effort.'])

    def test_no_effort_flag_for_model_without_fields(self):
        self.choice['effort'] = None
        self.assertNotIn('--effort', self.run_fake()['launch_probe']['args'])

    def test_extra_roster_refused_before_final_and_key_revoked(self):
        with self.assertRaises(engines.EngineFailure) as raised:
            self.run_fake('extra-tool')
        self.assertEqual(raised.exception.code, 'tools_refused')
        self.assertEqual(self.keys.runs, {})
        self.assertEqual(len(self.usage), 1)

    def test_structured_output_startup_allowed_with_schema(self):
        out = self.run_fake('structured-output')
        self.assertEqual(out['subtype'], 'success')
        self.assertIn('--json-schema', out['launch_probe']['args'])
        self.assertEqual(self.keys.runs, {})

    def test_structured_output_refused_without_schema_flag(self):
        proc = Mock()
        proc.receive.return_value = fixture('claude-structured-init.json')
        def launch(argv, *args, **kwargs):
            index = argv.index('--json-schema')
            del argv[index:index + 2]
            return proc
        with patch.object(engines, 'Process', side_effect=launch), self.assertRaises(engines.EngineFailure) as raised:
            self.run_fake()
        self.assertEqual(raised.exception.code, 'tools_refused')
        self.assertEqual(self.keys.runs, {})
        proc.close.assert_called_once()

    def test_structured_output_does_not_allow_other_extras_or_missing_motet(self):
        for roster in (['StructuredOutput', 'mcp__motet__room_snapshot', 'Bash'], ['StructuredOutput']):
            init = dict(fixture('claude-structured-init.json'), tools=roster)
            proc = Mock()
            proc.receive.return_value = init
            with self.subTest(roster=roster), patch.object(engines, 'Process', return_value=proc), \
                 self.assertRaises(engines.EngineFailure) as raised:
                self.run_fake()
            self.assertEqual(raised.exception.code, 'tools_refused')

    def test_codex_status_matches_stderr_only(self):
        provider = engines.Provider('codex', fake_program(self.tmp.name, 'codex'), str(self.home), data_folder=self.tmp.name)
        status = 'Logged in using ChatGPT'
        for code, out, err, expected in (
                (0, '', status + '\n', None),
                (0, 'fictional diagnostic', status, None),
                (0, status, '', 'not_subscription'),
                (0, '', status + ' extra', 'not_subscription'),
                (0, '', 'Logged in using an API key', 'not_subscription'),
                (1, '', status, 'signed_out')):
            with self.subTest(code=code, out=out, err=err), patch.object(
                    engines, 'short_command', side_effect=[(0, '0.167.0', ''), (code, out, err)]):
                if expected is None:
                    provider.check()
                else:
                    with self.assertRaises(engines.EngineFailure) as raised:
                        provider.check()
                    self.assertEqual(raised.exception.code, expected)

    def test_claude_auth_json_on_stderr_is_not_accepted(self):
        auth = '{"loggedIn":true,"authMethod":"claude.ai"}'
        with patch.object(engines, 'short_command', side_effect=[(0, '2.1.323', ''), (0, '', auth)]), \
             self.assertRaises(engines.EngineFailure) as raised:
            self.provider.check()
        self.assertEqual(raised.exception.code, 'signed_out')

    def test_timeout_kills_process_and_revokes_key(self):
        with self.assertRaises(engines.EngineFailure) as raised:
            self.run_fake('timeout', timeout=.2)
        self.assertEqual(raised.exception.code, 'timeout')
        self.assertEqual(self.keys.runs, {})
        self.assertEqual(list(self.home.iterdir()), [])

    def test_warning_does_not_stop_success_but_rejected_allowance_does(self):
        self.assertEqual(self.run_fake('warning')['subtype'], 'success')
        with self.assertRaises(engines.EngineFailure) as raised:
            self.run_fake('allowance')
        self.assertEqual(raised.exception.code, 'allowance')
        self.assertEqual(raised.exception.reset, '4:00 PM')

    def test_dead_expired_wrong_run_and_new_generation_keys_refused(self):
        for condition in ('closed', 'expired', 'generation', 'id'):
            key, run = self.keys.open(self.generation, time.monotonic() + 1, [TOOL], lambda *a: {})
            if condition == 'closed': self.keys.close(key)
            if condition == 'expired': run['end'] = 0
            if condition == 'generation': self.generation += 1
            with self.subTest(condition=condition), self.assertRaises(engines.EngineFailure):
                self.keys.dispatch(key, 'wrong' if condition == 'id' else run['id'], run['generation'], 'tools/list', {})
            self.keys.close(key)

    def test_call_cap_unknown_tools_and_generation_change_during_call(self):
        key, run = self.keys.open(self.generation, time.monotonic() + 5, [TOOL], lambda *a: {})
        run['ready'].set()
        args = (key, run['id'], run['generation'], 'tools/call', {'name': TOOL['name']})
        for _ in range(24): self.keys.dispatch(*args)
        with self.assertRaises(engines.EngineFailure): self.keys.dispatch(*args)
        self.assertEqual(run['count'], 24)
        run['count'] = 0
        with self.assertRaises(engines.EngineFailure):
            self.keys.dispatch(key, run['id'], run['generation'], 'tools/call', {'name': 'Bash'})
        def changed(*a):
            self.generation += 1
            return {}
        run['call'] = changed
        with self.assertRaises(engines.EngineFailure): self.keys.dispatch(*args)

    def test_missing_unsupported_binary_and_signin_fail_closed(self):
        provider = engines.Provider('claude', str(Path(self.tmp.name) / 'missing'), str(self.home), data_folder=self.tmp.name)
        with self.assertRaises(engines.EngineFailure) as raised: provider.check()
        self.assertEqual(raised.exception.code, 'binary_missing')
        variants = [([(0, '1.0.0', '')], 'binary_version'),
                    ([(0, '2.1.323', ''), (1, '{"loggedIn":false}', '')], 'signed_out'),
                    ([(0, '2.1.323', ''), (0, '{"loggedIn":true,"authMethod":"api_key"}', '')], 'not_subscription'),
                    ([(0, '2.1.323', ''), (0, '{"loggedIn":true,"authMethod":"claude.ai"}', ''), (0, '--tools', '')], 'tools_refused')]
        for replies, expected in variants:
            with self.subTest(expected=expected), patch.object(engines, 'short_command', side_effect=replies), self.assertRaises(engines.EngineFailure) as raised:
                self.provider.check(launch=True)
            self.assertEqual(raised.exception.code, expected)
        self.assertIn('--permission-prompts', self.provider.unsupported_flags)

    def test_real_help_fixture_accepts_flags_and_missing_safety_flags_fail_closed(self):
        help_text = (FIXTURES / 'claude-2.1.323-help.txt').read_text(encoding='utf-8')
        self.assertIn('Disable all skills and commands', help_text)
        self.provider.check(launch=True)
        self.assertEqual(self.provider.unsupported_flags, [])
        for flag in engines.CLAUDE_FLAGS:
            replies = [(0, '2.1.323', ''), (0, '{"loggedIn":true,"authMethod":"claude.ai"}', ''),
                       (0, help_text.replace(flag, '').replace('--system-prompt[-file]', '' if flag == '--system-prompt-file' else '--system-prompt[-file]'), '')]
            with self.subTest(flag=flag), patch.object(engines, 'short_command', side_effect=replies):
                with self.assertRaises(engines.EngineFailure) as raised:
                    self.provider.check(launch=True)
                self.assertEqual(raised.exception.code, 'tools_refused')
                self.assertEqual(self.provider.unsupported_flags, [flag])

    def test_wrong_auth_and_rate_limit_shapes_fail_cleanly(self):
        for auth in ('[]', 'null', '"wrong"', '1'):
            with patch.object(engines, 'short_command', side_effect=[(0, '2.1.323', ''), (0, auth, '')]):
                with self.assertRaises(engines.EngineFailure) as raised:
                    self.provider.check()
                self.assertEqual(raised.exception.code, 'provider_unavailable')
        for info in (None, [], 'wrong', 1):
            self.assertEqual(engines.result_failure({'type': 'rate_limit_event', 'rate_limit_info': info}).code,
                             'provider_unavailable')

    def test_mcp_only_exposes_tools_and_stopped_errors(self):
        requests = [dict(id=1, method='initialize'), dict(id=2, method='resources/list'), dict(id=3, method='tools/call', params={'name': 'room_snapshot'})]
        output = io.StringIO()
        with patch.object(engine_mcp, 'forward', return_value={'content': [{'type': 'text', 'text': 'fictional'}]}) as forward:
            engine_mcp.serve(io.BytesIO(('\n'.join(json.dumps(r) for r in requests)+'\n').encode()), output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(replies[0]['result']['capabilities'], {'tools': {}})
        self.assertEqual(replies[1]['error']['message'], 'stopped')
        self.assertEqual(forward.call_count, 1)

    def test_codex_recording_usage_shape_has_no_money(self):
        events = [json.loads(line) for line in fixture('codex-tools.json')['stdout'].splitlines()]
        usage = next(e['usage'] for e in events if e['type'] == 'turn.completed')
        self.assertEqual(engines.usage_numbers(usage), usage)

    def test_new_generation_interrupts_silent_child_promptly(self):
        timer = threading.Timer(.1, lambda: setattr(self, 'generation', 2))
        timer.start()
        try:
            started = time.monotonic()
            with self.assertRaises(engines.EngineFailure) as raised:
                self.run_fake('timeout', timeout=5)
            self.assertEqual(raised.exception.code, 'superseded')
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(self.keys.runs, {})
        finally:
            timer.cancel(); timer.join()

    def test_timeout_kills_child_before_waiting_for_blocked_handler(self):
        entered, release, launched = threading.Event(), threading.Event(), threading.Event()
        processes, failures = [], []
        original = engines.Process
        def process(*a, **kw):
            child = original(*a, **kw); processes.append(child); launched.set(); return child
        def call(*a):
            entered.set(); release.wait(3); return {}
        def run():
            try:
                engines.run_claude(self.provider, self.keys, 1, self.choice, 'Fictional system.', 'timeout', {},
                                   [TOOL], call, port=0, timeout=.5)
            except engines.EngineFailure as failure:
                failures.append(failure.code)
        with patch.object(engines, 'Process', side_effect=process):
            worker = threading.Thread(target=run)
            worker.start()
            self.assertTrue(launched.wait(1))
            key, current = next(iter(self.keys.runs.items()))
            self.assertTrue(current['ready'].wait(1))
            def dispatch():
                try:
                    self.keys.dispatch(key, current['id'], 1, 'tools/call', {'name': 'room_snapshot'})
                except engines.EngineFailure:
                    pass
            callback = threading.Thread(target=dispatch)
            callback.start()
            try:
                self.assertTrue(entered.wait(1))
                processes[0].proc.wait(timeout=2)
                self.assertTrue(worker.is_alive(), 'Reconciliation must wait for the handler after killing the child.')
                self.assertEqual(self.keys.runs, {})
            finally:
                release.set(); callback.join(2); worker.join(2)
        self.assertEqual(failures, ['timeout'])

    def test_close_waits_for_inflight_call_then_releases_session(self):
        entered, finish, closed = threading.Event(), threading.Event(), threading.Event()
        def call(*args):
            entered.set(); finish.wait(2); return {}
        key, run = self.keys.open(1, time.monotonic() + 5, [TOOL], call)
        run['ready'].set()
        def dispatch():
            try:
                self.keys.dispatch(key, run['id'], 1, 'tools/call', {'name': 'room_snapshot'})
            except engines.EngineFailure:
                pass
        worker = threading.Thread(target=dispatch)
        worker.start(); self.assertTrue(entered.wait(1))
        closer = threading.Thread(target=lambda: (self.keys.close(key), closed.set()))
        closer.start()
        self.assertFalse(closed.wait(.05))
        finish.set(); worker.join(2); closer.join(2)
        self.assertTrue(closed.is_set())
        self.assertIsNone(run['call'])


class OfficerEngineTests(unittest.TestCase):
    def setUp(self):
        self.f = evidence_fixtures.OfficerCapabilityTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.provider = Mock()
        self.provider.unsupported_flags = []
        self.provider.catalog.return_value = rows()
        self.now = 1000
        self.manager = engines.Catalog({'claude': self.provider}, lambda: rows(), clock=lambda: self.now)
        self.manager.select('claude', 'fictional-orbit', 'steady', lambda c: None)
        self.provider.check.reset_mock()
        self.patches = [patch.object(server, 'ENGINES', self.manager), patch.object(server, 'ENGINE_CHOICE', self.manager.choice),
                        patch.object(server, 'HOME', self.f.home), patch.object(server, 'OFFICER_MODEL', 'fictional-orbit'),
                        patch.object(server, 'OFFICER_MODEL_ERROR', '')]
        for item in self.patches:
            item.start(); self.addCleanup(item.stop)
        self.turns = [{'role': 'user', 'content': 'What happened in the fictional room?'}]

    def ask(self, run):
        with patch.object(engines, 'run_claude', side_effect=run), patch.object(server, 'anthropic_call', side_effect=AssertionError('no API fallback')):
            return server.officer_ask(self.turns, call=lambda *a, **kw: self.fail('API called'), context={'scope': 'room'})

    def test_plan_runner_uses_dispatch_budget_remaining_time(self):
        now=[100.0]
        budget=server.RequestBudget(server.BudgetPolicy(max_seconds=30),clock=lambda:now[0])
        now[0]+=24
        def run(*args,**kwargs):
            self.assertGreater(kwargs['timeout'],0)
            self.assertLessEqual(kwargs['timeout'],6)
            with patch.object(server,'officer_tool_call',wraps=server.officer_tool_call) as tool:
                args[8]('room_snapshot',{})
            self.assertLessEqual(tool.call_args.kwargs['end']-time.monotonic(),6)
            return {'result':'Fictional answer.'}
        with patch.object(engines,'run_claude',side_effect=run) as runner:
            out=server.officer_exchange(self.turns,None,budget=budget,
                                       engine=(self.manager.choice,self.manager.generation))
        runner.assert_called_once()
        self.assertNotIn('error',out)
        now[0]+=6
        with patch.object(engines,'run_claude') as runner:
            out=server.officer_exchange(self.turns,None,budget=budget,
                                       engine=(self.manager.choice,self.manager.generation))
        runner.assert_not_called()
        self.assertIn('No plan call was attempted',out['error'])

    def assert_legacy_free_text_refused(self, name):
        def run(*args, **kwargs):
            args[8](name, {})
            return {'result': 'UNCHECKED recorded narrative'}
        with patch.object(server, 'officer_tool', return_value={'recorded': 'fictional'}):
            out = self.ask(run)
        self.assertTrue(out['partial'])
        self.assertNotIn('UNCHECKED', str(out))
        self.assertNotIn('receipt', out)
        self.assertEqual(out['actions'], [])

    def test_search_history_free_text_is_not_published(self):
        self.assert_legacy_free_text_refused('search_history')

    def test_session_day_summary_free_text_is_not_published(self):
        self.assert_legacy_free_text_refused('session_day_summary')

    def test_list_agents_free_text_is_not_published(self):
        self.assert_legacy_free_text_refused('list_agents')

    def test_agent_timeline_free_text_is_not_published(self):
        self.assert_legacy_free_text_refused('agent_timeline')

    def test_search_events_free_text_is_not_published(self):
        self.assert_legacy_free_text_refused('search_events')

    def test_events_since_free_text_is_not_published(self):
        self.assert_legacy_free_text_refused('events_since')

    def test_open_session_link_free_text_is_not_published(self):
        self.assert_legacy_free_text_refused('open_session_link')

    def assert_usage_report_checked(self, name):
        def run(*args, **kwargs):
            args[8](name, {})
            return {'result': 'Fictional usage report.'}
        with patch.object(server, 'officer_tool', return_value={'report': 'fictional'}):
            out = self.ask(run)
        self.assertEqual(out['text'], 'Fictional usage report.')
        self.assertTrue(out['evidence_checked'])
        self.assertIn('receipt', out)

    def test_officer_spend_keeps_existing_checked_path(self):
        self.assert_usage_report_checked('officer_spend')

    def test_anthropic_spend_keeps_existing_checked_path(self):
        self.assert_usage_report_checked('anthropic_spend')

    def test_new_question_not_held_while_resumed_question_has_claim(self):
        for phase in ('prepare', 'exchange'):
            with self.subTest(phase=phase):
                pending = dict(turns=self.turns, context={'scope': 'room'}, request_id='earlier')
                self.manager.pending_question = pending
                claim = self.manager.claim_question(pending, self.manager.generation)
                try:
                    with patch.object(self.manager, 'prepare', side_effect=engines.EngineFailure('allowance')) if phase == 'prepare' else patch.object(server, 'officer_exchange', return_value={'error': 'Motet has stopped'}):
                        out = self.ask(lambda *a, **kw: self.fail('run should not happen'))
                    self.assertTrue(out['question_refused'])
                    self.assertEqual(out['error'], 'Motet is busy with an earlier question. Ask again in a moment.')
                    self.assertNotIn('engine_state', out)
                    self.assertIs(self.manager.pending_question, pending)
                    self.assertEqual(self.manager.pending_claim, claim)
                finally:
                    self.manager.release_question(claim)

    def test_stream_breach_stops_engine(self):
        out = self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('unsafe_run')))
        self.assertEqual(out['engine_state']['state'], 'cant_run')
        self.assertEqual(out['engine_state']['reason_code'], 'unsafe_run')

    def test_legacy_structured_references_validate_and_erasure_filters_answer(self):
        self.f.seed()
        def run(*args, **kwargs):
            result = args[8]('search_history', {'query': 'pricing'})
            refs = ['deck:' + row['id'] for row in result['events']]
            self.assertTrue(refs)
            return {'structured_output': dict(text='Checked legacy answer.', references=refs, assertions=[])}
        out = self.ask(run)
        self.assertTrue(out['evidence_checked'])
        self.assertIn('receipt', out)
        self.f.history.delete(all=True)
        publication = server.officer_publication(out['receipt'], out['text'])
        self.assertFalse(publication['valid'])
        self.assertNotIn('Checked legacy answer.', publication['answer']['text'])

    def test_two_http_retries_claim_one_held_question(self):
        pending = dict(turns=self.turns, context={'scope': 'room'}, request_id='fictional-held')
        self.manager.pending_question = pending
        entered, release = threading.Event(), threading.Event()
        results = []
        def run(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return {'result': 'One answer'}
        handlers = [self.engine_handler('/officer/engines/retry', {'source': 'claude'}) for _ in range(2)]
        with patch.object(engines, 'run_claude', side_effect=run) as runner:
            first = threading.Thread(target=lambda: results.append(handlers[0].engines_http('POST')))
            first.start()
            try:
                self.assertTrue(entered.wait(2))
                second = handlers[1].engines_http('POST')
                self.assertEqual(second[0], 200)
                self.assertIn('already being answered', second[1]['answer']['error'])
            finally:
                release.set(); first.join(3)
            runner.assert_called_once()
        self.assertEqual(results[0][1]['answer']['text'], 'One answer')
        self.assertIsNone(self.manager.pending_question)
        # A caller which read the old object before the first finished still cannot claim it.
        self.assertIsNone(self.manager.claim_question(pending, self.manager.generation))

    def test_automatic_and_manual_recovery_share_claim(self):
        self.manager.pending_question = dict(turns=self.turns, context={'scope': 'room'}, request_id='held')
        self.manager.stop('claude', engines.EngineFailure('allowance', self.now))
        entered, release = threading.Event(), threading.Event()
        def run(*a, **kw):
            entered.set()
            self.assertTrue(release.wait(3))
            return {'result': 'Recovered once'}
        with patch.object(engines, 'run_claude', side_effect=run) as runner:
            automatic = threading.Thread(target=server.engine_allowance_tick)
            automatic.start()
            try:
                self.assertTrue(entered.wait(2))
                _, out = self.engine_handler('/officer/engines/retry', {'source': 'claude'}).engines_http('POST')
                self.assertIn('already being answered', out['answer']['error'])
            finally:
                release.set(); automatic.join(3)
            runner.assert_called_once()

    def test_claimant_alone_can_finish_or_restore_same_generation(self):
        pending = dict(turns=self.turns, context={'scope': 'room'}, request_id='held')
        self.manager.pending_question = pending
        generation = self.manager.generation
        claim = self.manager.claim_question(pending, generation)
        self.assertIsNotNone(claim)
        self.assertFalse(self.manager.set_question(None, generation, request_id='held'))
        self.assertFalse(self.manager.set_question(dict(pending), generation))
        self.assertTrue(self.manager.set_question(dict(pending), generation, claim, 'held'))
        self.manager.generation += 1
        self.assertFalse(self.manager.set_question(None, generation, claim, 'held'))
        self.assertFalse(self.manager.set_question(None, self.manager.generation, claim, 'held'))
        self.manager.release_question(claim)
        self.assertIsNotNone(self.manager.pending_question)

    def test_call_limit_fails_only_answer_and_next_question_runs(self):
        def run(*args, **kwargs):
            keys = engines.RunKeys(lambda: 1)
            key, active = keys.open(1, time.monotonic() + 5, [TOOL], lambda *a: {})
            active['ready'].set()
            try:
                for _ in range(25):
                    keys.dispatch(key, active['id'], 1, 'tools/call', {'name': TOOL['name']})
            finally:
                keys.close(key)
        out = self.ask(run)
        self.assertTrue(out['partial'])
        self.assertNotIn('engine_state', out)
        self.assertFalse(self.manager.stops)
        self.assertIsNone(self.manager.pending_question)
        self.provider.check.assert_not_called()
        self.assertEqual(self.ask(lambda *a, **kw: {'result': 'Next answer'})['text'], 'Next answer')

    def test_unknown_codex_item_fails_only_answer(self):
        import test_engines_codex
        with tempfile.TemporaryDirectory() as directory:
            provider = engines.Provider('codex', test_engines_codex.fake_codex(directory), directory, data_folder=directory)
            def run(*args, **kwargs):
                return engines.run_codex(provider, engines.RunKeys(lambda: 1), 1, self.manager.choice,
                                         'Rules', 'MODE:todo_list', {}, [TOOL], lambda *a: {}, port=0)
            out = self.ask(run)
        self.assertTrue(out['partial'])
        self.assertNotIn('engine_state', out)
        self.assertFalse(self.manager.stops)
        self.provider.check.assert_not_called()
        self.assertEqual(self.ask(lambda *a, **kw: {'result': 'Next answer'})['text'], 'Next answer')

    def test_structured_evidence_checked_signed_and_published(self):
        def run(*args, **kwargs):
            self.assertNotIn('finish_answer', {t['name'] for t in args[7]})
            result = args[8]('room_snapshot', {})
            q = result['quantities'][0]
            return {'structured_output': dict(text='Observed {{quantity:' + q['ref'] + '}}.', references=[], assertions=[q])}
        out = self.ask(run)
        self.assertIn('receipt', out)
        self.assertTrue(out['evidence_checked'])
        self.assertEqual(out['engine'], 'claude')

    def test_structured_final_without_reads_uses_its_checked_text(self):
        out = self.ask(lambda *a, **kw: {'result': '', 'structured_output':
                       {'text': 'Fictional structured answer.', 'references': [], 'assertions': []}})
        self.assertEqual(out['text'], 'Fictional structured answer.')
        self.assertIn('receipt', out)

    def test_free_text_after_reads_not_published_actions_withheld(self):
        def run(*args, **kwargs):
            args[8]('room_snapshot', {})
            args[8]('room_filter', {'agent': 'Ada'})
            return {'result': 'UNVERIFIED FICTIONAL TEXT'}
        out = self.ask(run)
        self.assertNotIn('UNVERIFIED', str(out))
        self.assertIn('did not finish the source checks', out['text'])
        self.assertEqual(out['actions'], [])

    def test_supplied_at_return_and_erasure_before_next_call_stops(self):
        self.f.add('Fictional erased evidence.')
        self.f.settle_archive()
        sessions = []
        original = server.officer_evidence_session
        def start():
            session = original(); sessions.append(session); return session
        def run(*args, **kwargs):
            args[8]('evidence_query', self.f.query())
            self.assertTrue(sessions[0].supplied)
            self.f.history.delete(all=True)
            self.assertEqual(args[8]('room_snapshot', {}), {'status': 'stopped'})
            return {'result': 'Fictional erased evidence.'}
        with patch.object(server, 'officer_evidence_session', side_effect=start):
            out = self.ask(run)
        self.assertEqual(out['verification'], 'filtered')
        self.assertNotIn('Fictional erased evidence.', str(out))

    def test_erasure_during_call_never_returns_erased_result(self):
        self.f.add('Secret fictional body.')
        self.f.settle_archive()
        original = EvidenceSession.tool
        def erase(session, name, inp):
            result = original(session, name, inp)
            self.f.history.delete(all=True)
            return result
        def run(*args, **kwargs):
            self.assertEqual(args[8]('evidence_query', self.f.query()), {'status': 'stopped'})
            return {'result': 'Secret fictional body.'}
        with patch.object(EvidenceSession, 'tool', erase):
            out = self.ask(run)
        self.assertEqual(out['verification'], 'filtered')
        self.assertNotIn('Secret fictional body.', str(out))

    def test_no_read_text_and_room_actions_are_publication_gated(self):
        def run(*args, **kwargs):
            args[8]('room_filter', {'agent': 'Ada'})
            return {'result': 'Fictional answer.'}
        original = server.officer_publication
        calls = []
        def publish(receipt, text):
            calls.append(text)
            return original(receipt, text)
        with patch.object(server, 'officer_publication', side_effect=publish):
            out = self.ask(run)
        self.assertTrue(calls)
        self.assertIn('receipt', out)
        with patch.object(server, 'officer_publication', return_value=dict(status='invalid', warnings=[])):
            out = self.ask(run)
        self.assertEqual(out['actions'], [])
        self.assertNotIn('receipt', out)

    def test_removed_choice_keeps_saved_name_after_restart(self):
        self.manager.choice['effort_label'] = 'Balanced'
        server.save_engine_choice(self.manager.choice)
        server.load_officer_model()
        self.manager.choice = server.ENGINE_CHOICE
        self.provider.catalog.return_value = []
        self.manager.refresh('claude', force=True)
        status, out = self.read_engines()
        self.assertEqual(status, 200)
        self.assertEqual(out['choice']['display_name'], 'Orbit')
        self.assertEqual(out['choice']['effort_label'], 'Balanced')
        self.assertEqual(out['sources']['claude']['state'], 'no_longer_offered')

    def test_loads_existing_choices_with_no_effort_label(self):
        old = {k: v for k, v in self.manager.choice.items() if k != 'effort_label'}
        for with_display_name in (True, False):
            with self.subTest(with_display_name=with_display_name):
                if not with_display_name:
                    old.pop('display_name')
                server.save_engine_choice(old)
                server.load_officer_model()
                self.assertEqual(server.ENGINE_CHOICE, old)

    def test_loads_pre_change_choice_with_spelled_effort_label(self):
        old = dict(self.manager.choice, effort='xhigh', effort_label='xhigh', effort_order=['steady', 'xhigh'],
                   notice="Motet used xhigh because Orbit doesn't offer max.")
        server.save_officer_model(old)            # written without the marker, as before the spelling rule
        server.load_officer_model()
        # The label is respelled and a pending notice saved before the rule (it may name raw ids) is dropped.
        self.assertEqual(server.ENGINE_CHOICE, dict(old, effort_label='Extra High', notice=''))

    def test_pre_change_notice_is_dropped_even_with_a_provider_label(self):
        old = dict(self.manager.choice, effort='quick', effort_label='Quick', effort_order=['quick', 'xhigh'],
                   notice="Motet used Quick because Orbit doesn't offer xhigh.")
        server.save_officer_model(old)
        server.load_officer_model()
        self.assertEqual(server.ENGINE_CHOICE, dict(old, notice=''))

    def test_large_saved_choice_with_marker_survives_restart(self):
        levels = ['level%02d%s' % (i, 'x' * 110) for i in range(32)]
        choice = dict(self.manager.choice, effort=levels[0], effort_order=levels,
                      effort_label=engines.effort_label(levels[0]), notice='n' * 800)
        self.assertGreater(len(json.dumps({'schema_version': 3, 'choice': dict(choice, labels_spelled=True)}).encode()), 4096)
        server.save_engine_choice(choice)
        server.load_officer_model()
        self.assertEqual(server.ENGINE_CHOICE, choice)

    def test_choice_with_merged_order_over_32_levels_reloads(self):
        first = ['a%02d' % i for i in range(32)]
        second = ['b%02d' % i for i in range(32)]
        self.provider.catalog.return_value = [dict(rows(first)[0]), dict(rows(second)[0], id='fictional-lark', display_name='Lark')]
        self.now += engines.TTL
        choice = self.manager.select('claude', 'fictional-orbit', first[0], server.save_engine_choice, intent='effort')
        self.assertGreater(len(choice['effort_order']), 32)
        server.load_officer_model()
        self.assertEqual(server.ENGINE_CHOICE, choice)
        # Effort resolution after the reload still works with the long saved order: switch to the other model.
        self.manager.choice = server.ENGINE_CHOICE
        switched = self.manager.select('claude', 'fictional-lark', first[0], server.save_engine_choice, intent='model')
        self.assertEqual(switched['model'], 'fictional-lark')
        self.assertIn(switched['effort'], second)

    def test_new_choice_keeps_its_pending_notice_across_reload(self):
        choice = dict(self.manager.choice, notice="Motet used Steady because Orbit doesn't offer Deep.")
        server.save_engine_choice(choice)
        server.load_officer_model()
        self.assertEqual(server.ENGINE_CHOICE, choice)

    def test_oversized_saved_notice_is_refused_before_any_clearing(self):
        old = dict(self.manager.choice, effort='xhigh', effort_label='xhigh', effort_order=['xhigh'], notice='n' * 801)
        server.save_officer_model(old)
        server.load_officer_model()
        self.assertIsNone(server.ENGINE_CHOICE)

    def test_number_only_effort_ids_are_shown_as_sent(self):
        self.assertEqual(engines.effort_label('123'), '123')
        self.assertEqual(engines.effort_label('level_2'), 'Level 2')

    def test_notice_spells_raw_effort_label_from_pre_change_choice(self):
        self.manager.choice.update(effort='xhigh', effort_label='xhigh', effort_order=['steady', 'xhigh'])
        self.provider.catalog.return_value = rows(['steady'])
        self.now += engines.TTL
        choice, _ = self.manager.prepare(server.save_engine_choice)
        self.assertEqual(choice['notice'], "Motet used Steady because Orbit doesn't offer Extra High.")

    def test_long_generated_effort_label_survives_restart(self):
        level = 'x' + 'a' * 199
        self.provider.catalog.return_value = rows([level])
        self.now += engines.TTL
        choice = self.manager.select('claude', 'fictional-orbit', level, server.save_engine_choice, intent='effort')
        self.assertEqual(choice['effort'], level)
        self.assertEqual(choice['effort_label'], 'Extra A' + 'a' * 193)
        server.load_officer_model()
        self.assertEqual(server.ENGINE_CHOICE, choice)

    def test_unadjusted_post_announces_server_selected_effort_once(self):
        self.manager.choice.update(effort='deep', effort_label='Thorough')
        self.provider.catalog.return_value = rows() + [
            engines.model_row('fictional-lark', 'Lark', ['gentle', 'steady'], labels={'steady': 'Steady'})]
        self.now += engines.TTL
        status, out = self.engine_handler('/officer/engines/choice',
            dict(source='claude', model='fictional-lark', effort='deep', intent='model')).engines_http('POST')
        self.assertEqual(status, 200)
        self.assertEqual(out['choice']['effort'], 'steady')
        notice = "Motet used Steady because Lark doesn't offer Thorough."
        self.assertEqual(out['choice']['notice'], notice)
        for intent in ('model', 'effort'):
            with self.subTest(intent=intent):
                same = dict(source='claude', model='fictional-lark', effort='steady', intent=intent)
                status, out = self.engine_handler('/officer/engines/choice', same).engines_http('POST')
                self.assertEqual(status, 200)
                self.assertEqual(out['choice']['notice'], notice)
        run = lambda *a, **kw: {'result': 'Fictional answer.'}
        self.assertTrue(self.ask(run)['text'].startswith(notice))
        self.assertNotIn('Motet used', self.ask(run)['text'])

    def test_explicit_effort_pick_does_not_announce_an_adjustment(self):
        self.manager.choice['effort'] = 'deep'
        self.provider.catalog.return_value = rows() + [
            engines.model_row('fictional-lark', 'Lark', ['gentle', 'steady'])]
        self.now += engines.TTL
        body = dict(source='claude', model='fictional-lark', effort='deep', intent='effort')
        self.assertEqual(self.engine_handler('/officer/engines/choice', body).engines_http('POST')[0], 400)
        self.assertEqual(self.manager.choice['effort'], 'deep')
        body['effort'] = 'gentle'
        status, out = self.engine_handler('/officer/engines/choice', body).engines_http('POST')
        self.assertEqual(status, 200)
        self.assertEqual(out['choice']['effort'], 'gentle')
        self.assertEqual(out['choice']['notice'], '')
        self.assertEqual(self.ask(lambda *a, **kw: {'result': 'Fictional answer.'})['text'], 'Fictional answer.')

    def test_legacy_get_exposes_active_effort_and_automatic(self):
        self.manager.choice = None
        for model, low, expected in (('fictional-orbit', True, 'low'), ('fictional-orbit', False, None), (server.AUTOMATIC, True, None)):
            with patch.object(server, 'OFFICER_MODEL', model), patch.object(server, 'ENGINE_CHOICE', None), patch.object(server, 'OFFICER_CATALOG',
                    dict(key=server.officer_model_key(), at=time.monotonic(), models=[dict(rows()[0], low_effort=low)])):
                out = self.read_engines()[1]
                self.assertEqual(out['choice']['source'], 'api')
                self.assertEqual(out['choice']['effort'], expected)
                self.assertEqual(out['choice']['effort_label'], 'Automatic' if model == server.AUTOMATIC else (expected and expected.capitalize()))

    def test_effort_notice_once_after_successful_publication(self):
        self.manager.choice['notice'] = 'The effort is now steady.'
        run = lambda *a, **kw: {'result': 'Fictional answer.'}
        first = self.ask(run)
        second = self.ask(run)
        self.assertTrue(first['text'].startswith('The effort is now steady.'))
        self.assertNotIn('effort is now', second['text'])
        server.load_officer_model()
        self.assertEqual(server.ENGINE_CHOICE['notice'], '')
        self.assertEqual(server.ENGINE_CHOICE['effort'], 'steady')

    def test_oversized_question_refused_without_stop_or_retry_and_next_question_runs(self):
        with patch.object(engines, 'MAX_INPUT', 1), patch.object(engines, 'Process') as launch:
            refused = server.officer_ask(self.turns, context={'scope': 'room'})
        launch.assert_not_called()
        self.assertEqual(refused['error'], 'This question is too long for the engine.')
        self.assertNotIn('engine_state', refused)
        self.assertEqual(self.manager.stops, {})
        self.assertIsNone(self.manager.pending_question)
        self.turns = [{'role': 'user', 'content': 'A shorter question?'}]
        self.assertEqual(self.ask(lambda *a, **kw: {'result': 'Next answer.'})['text'], 'Next answer.')

    def test_oversized_resumed_question_is_not_held_again(self):
        self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
        with patch.object(engines, 'run_claude', side_effect=engines.EngineFailure('input_too_long')):
            out = server.engine_allowance_tick()
        self.assertEqual(out['error'], 'This question is too long for the engine.')
        self.assertEqual(self.manager.stops, {})
        self.assertIsNone(self.manager.pending_question)
        status, view = self.engine_handler('/officer/engines', {}).engines_http('GET')
        self.assertEqual(status, 200)
        self.assertEqual(view['answer']['error'], 'This question is too long for the engine.')
        self.assertFalse(view['pending_question'])

    def test_failure_retains_question_and_never_calls_api(self):
        out = self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance')))
        self.assertEqual(out['engine_state']['reason_code'], 'allowance')
        self.assertEqual(self.manager.pending_question['turns'], self.turns)
        with patch.object(engines, 'run_claude', side_effect=AssertionError('stopped')):
            out = server.officer_ask(self.turns, call=lambda *a, **kw: self.fail('API fallback'), context={'scope': 'room'})
        self.assertEqual(out['error'], 'Motet has stopped')

    def test_automatic_reset_answers_held_question_and_says_so_once(self):
        original = copy.deepcopy(self.manager.choice)
        generation = self.manager.generation
        self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 1100)))
        with patch.object(engines, 'run_claude', return_value={'result': 'The held answer.'}) as run:
            self.now = 1099
            self.assertIsNone(server.engine_allowance_tick())
            run.assert_not_called()
            self.now = 1101
            out = server.engine_allowance_tick()
            self.assertEqual(out['text'], "Your Claude allowance is back, so I've carried on.\n\nThe held answer.")
            self.assertIn('receipt', out)
            self.assertIsNone(self.manager.pending_question)
            self.assertEqual(self.manager.choice, original)
            self.assertEqual(self.manager.generation, generation)
            self.assertIsNone(server.engine_allowance_tick())
            run.assert_called_once()
        second = self.ask(lambda *a, **kw: {'result': 'Next answer.'})
        self.assertEqual(second['text'], 'Next answer.')
        self.assertEqual(self.manager.allowance_notices, {})

    def test_automatic_reset_refused_run_restops_with_new_reset(self):
        self.manager.pending_question = {'turns': self.turns, 'context': {'scope': 'room'}}
        self.manager.stop('claude', engines.EngineFailure('allowance', 1000))
        with patch.object(engines, 'run_claude', side_effect=engines.EngineFailure('allowance', 1200)) as run:
            out = server.engine_allowance_tick()
            self.assertEqual(out['engine_state']['reason'], engines.reason('claude', 'allowance', 1200))
            self.assertEqual(out['engine_state']['reset_at'], 1200)
            self.assertIsNone(server.engine_allowance_tick())
            run.assert_called_once()
        self.assertIsNotNone(self.manager.pending_question)
        self.assertEqual(self.manager.allowance_notices, {})
        self.now = 1201
        with patch.object(engines, 'run_claude', return_value={'result': 'Recovered.'}):
            self.assertTrue(server.engine_allowance_tick()['text'].startswith('Your Claude allowance is back'))

    def test_refused_past_reset_runs_automatically_exactly_once(self):
        first = self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
        for reset in (900, 800):
            with patch.object(engines, 'run_claude', side_effect=engines.EngineFailure('allowance', reset)) as run:
                for _ in range(5):
                    server.engine_allowance_tick()
                self.assertEqual(run.call_count, 1 if reset == 900 else 0)
        self.assertEqual(self.manager.stops['claude']['reset_at'], 900)
        self.assertEqual(self.manager.pending_question['request_id'], first['request_id'])

    def test_recovery_updates_original_history_row(self):
        first = self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
        with self.f.history.lock:
            before = self.f.history.db.execute('SELECT COUNT(*) FROM officer_entries').fetchone()[0]
        with patch.object(engines, 'run_claude', return_value={'result': 'Recovered once.'}):
            recovered = server.engine_allowance_tick()
        self.assertEqual(recovered['request_id'], first['request_id'])
        # The automatic answer is not history until its last GET publication check.
        published = self.read_engines()[1]['answer']
        self.assertNotIn('_history_publication', published)
        self.assertEqual(published['request_id'], first['request_id'])
        with self.f.history.lock:
            self.assertEqual(self.f.history.db.execute('SELECT COUNT(*) FROM officer_entries').fetchone()[0], before)
            data = json.loads(self.f.history.db.execute('SELECT payload FROM officer_entries WHERE request_id=?',
                                                       (first['request_id'],)).fetchone()[0])
        self.assertEqual(data['state'], 'answered')
        self.assertIn('Recovered once.', data['answer'])

    def test_recovery_discards_erased_history_entry_without_running(self):
        for scope in ('matching', 'all'):
            with self.subTest(scope=scope):
                first = self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
                if scope == 'all':
                    self.f.history.delete(all=True)
                else:
                    with self.f.history.lock, self.f.history.window_db:
                        self.f.history.window_db.execute('DELETE FROM officer_window WHERE request_id=?', (first['request_id'],))
                with patch.object(engines, 'run_claude') as run:
                    self.assertIsNone(server.engine_allowance_tick())
                run.assert_not_called()
                self.assertIsNone(self.manager.pending_question)
                self.assertIsNone(self.manager.completed_answer)

    def test_erasure_after_pending_lookup_or_during_prepare_cancels_resume(self):
        for checkpoint in ('lookup', 'prepare', 'exchange'):
            with self.subTest(checkpoint=checkpoint):
                self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
                original = {'lookup': server.engine_pending_question,
                            'prepare': self.manager.prepare,
                            'exchange': server.officer_evidence_session}[checkpoint]
                def erase(*args, **kwargs):
                    value = original(*args, **kwargs)
                    self.f.history.delete(all=True)
                    return value
                target, name = ((self.manager, 'prepare') if checkpoint == 'prepare' else
                                (server, 'engine_pending_question' if checkpoint == 'lookup' else 'officer_evidence_session'))
                with patch.object(target, name, side_effect=erase), patch.object(engines, 'run_claude') as run:
                    out = server.engine_allowance_tick()
                run.assert_not_called()
                self.assertIn('removed from history', out['error'])
                self.assertIsNone(self.manager.pending_question)
                # Re-arm the fictional archive for the next independent held question.
                self.f.history.activate(self.f.history.epoch)
                self.manager.auto_attempted.clear()

    def test_erasing_unrelated_entry_preserves_held_question(self):
        other = self.ask(lambda *a, **kw: {'result': 'Earlier answer.'})
        self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
        with self.f.history.lock, self.f.history.db:
            self.f.history.db.execute('DELETE FROM officer_entries WHERE request_id=?', (other['request_id'],))
        with patch.object(engines, 'run_claude', return_value={'result': 'Held answer.'}) as run:
            self.assertIn('Held answer.', server.engine_allowance_tick()['text'])
        run.assert_called_once()

    def test_held_question_keeps_its_exact_conversation_after_three_days(self):
        words = '- The fictional parser uses `sample()` at /fictional/parser.py.'
        self.ask(lambda *a, **kw: {'result': words})
        self.f.now += 1
        self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 1100)))
        self.f.now += 3 * 86400
        self.now = 1101
        with self.f.history.lock:
            self.f.history._purge()
        self.assertEqual(self.f.history.officer_conversation({'scope': 'room'})['entries'], [])
        self.assertIsNotNone(server.engine_pending_question(self.manager))
        def resume(*args, **kwargs):
            self.assertIn(words, args[5])
            self.assertTrue({t['name'] for t in args[7]}.isdisjoint(server.officer_actions.NAMES))
            return {'result': 'The held fictional answer.'}
        with patch.object(engines, 'run_claude', side_effect=resume) as run:
            out = server.engine_allowance_tick()
        self.assertIn('The held fictional answer.', out['text'])
        self.assertNotIn('question_refused', out)
        self.assertIsNone(self.manager.pending_question)
        run.assert_called_once()

    def test_reopened_conversation_preserves_only_the_catalogs_actual_held_question(self):
        from deck_log import DeckLog
        words = '- The fictional parser uses `sample()` at /fictional/parser.py.'
        self.ask(lambda *a, **kw: {'result': words})
        self.f.now += 1
        self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 1100)))
        pending = self.manager.pending_question
        token = pending['history']['token']['window']
        previous = self.f.history
        previous.close()
        self.f.history = DeckLog(previous.root, clock=lambda: self.f.now, pending_window=token)
        with patch.object(server, 'HISTORY', self.f.history):
            self.f.now += 3 * 86400
            self.now = 1101
            with self.f.history.lock:
                self.f.history._purge()
            self.assertEqual(self.f.history.officer_conversation({'scope': 'room'})['entries'], [])
            self.assertIs(server.engine_pending_question(self.manager), pending)
            def resume(*args, **kwargs):
                self.assertIn(words, args[5])
                self.assertTrue({t['name'] for t in args[7]}.isdisjoint(server.officer_actions.NAMES))
                return {'result': 'The genuinely held answer.'}
            with patch.object(engines, 'run_claude', side_effect=resume) as run:
                out = server.engine_allowance_tick()
            self.assertIn('The genuinely held answer.', out['text'])
            self.assertIsNone(self.manager.pending_question)
            run.assert_called_once()

    def test_background_reset_without_time_stays_held_until_try_again(self):
        self.manager.pending_question = {'turns': self.turns, 'context': {'scope': 'room'}}
        self.manager.stop('claude', engines.EngineFailure('allowance'))
        self.now += 100000
        with patch.object(engines, 'run_claude', side_effect=AssertionError('must stay stopped')):
            self.assertIsNone(server.engine_allowance_tick())
        self.assertIsNotNone(self.manager.pending_question)
        self.assertTrue(self.manager.retry('claude'))
        self.assertEqual(self.ask(lambda *a, **kw: {'result': 'Retried.'})['text'], 'Retried.')

    def test_reset_notice_survives_failed_publication(self):
        self.manager.stop('claude', engines.EngineFailure('allowance', 1000))
        with patch.object(server, 'officer_publication', return_value=dict(status='invalid', warnings=[])):
            first = self.ask(lambda *a, **kw: {'result': 'Unpublished.'})
        self.assertNotIn('receipt', first)
        self.assertIn('claude', self.manager.allowance_notices)
        second = self.ask(lambda *a, **kw: {'result': 'Published.'})
        self.assertTrue(second['text'].startswith('Your Claude allowance is back'))
        self.assertEqual(self.manager.allowance_notices, {})

    def test_background_reset_waits_for_busy_question(self):
        self.manager.stop('claude', engines.EngineFailure('allowance', 1000))
        results = []
        with server.OFFICER_BUSY, server.OFFICER_BUSY:
            worker = threading.Thread(target=lambda: results.append(server.engine_allowance_tick()))
            worker.start(); worker.join(2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(results, [None])
        self.assertIn('claude', self.manager.stops)
        self.assertIsNone(server.engine_allowance_tick())
        self.assertNotIn('claude', self.manager.stops)

    def read_engines(self):
        handler = server.H.__new__(server.H)
        handler.path = '/officer/engines'
        handler.host_ok = lambda: True
        handler.keyed = lambda value: value == 'fictional-owner'
        handler.owner_keyed = lambda: handler.keyed(handler.headers.get('X-Live-Room-Key', ''))
        handler.headers = {'X-Live-Room-Key': 'fictional-owner'}
        handler.send = lambda code, body, *a: (code, json.loads(body))
        return handler.engines_http('GET')

    def test_allowance_resume_keeps_picker_waiting_until_answer_is_deliverable(self):
        context = {'scope': 'room'}
        request_id = '49d96f8a-1d21-47de-8398-4d839f529b05'
        self.manager.pending_question = dict(turns=self.turns, context=context, request_id=request_id)
        self.manager.stop('claude', engines.EngineFailure('allowance', 900))

        def resume(*args, **kwargs):
            status, view = self.read_engines()
            self.assertEqual(status, 200)
            self.assertEqual(view['sources']['claude']['state'], 'starting')
            self.assertNotIn('answer', view)
            return {'result': 'Recovered answer.'}

        with patch.object(engines, 'run_claude', side_effect=resume) as run:
            self.assertIn('Recovered answer.', server.engine_allowance_tick()['text'])
            run.assert_called_once()
        _, view = self.read_engines()
        self.assertEqual(view['sources']['claude']['state'], 'running')
        self.assertEqual(view['answer']['request_id'], request_id)
        self.assertEqual(view['answer']['context'], context)
        self.assertNotIn('answer', self.read_engines()[1])

    def test_background_answer_delivered_once_without_history(self):
        self.manager.pending_question = {'turns': self.turns, 'context': {'scope': 'room'}, 'request_id': 'fictional-origin'}
        self.manager.stop('claude', engines.EngineFailure('allowance', 1000))
        with patch.object(server, 'HISTORY', None), patch.object(engines, 'run_claude', return_value={'result': 'Recovered.'}):
            server.engine_allowance_tick()
            status, out = self.read_engines()
            self.assertEqual(status, 200)
            self.assertEqual(out['answer']['text'], "Your Claude allowance is back, so I've carried on.\n\nRecovered.")
            self.assertEqual(out['answer']['request_id'], 'fictional-origin')
            self.assertEqual(out['answer']['context'], {'scope': 'room'})
            self.assertNotIn('answer', self.read_engines()[1])

    def test_background_answer_is_revalidated_at_delivery(self):
        self.manager.pending_question = {'turns': self.turns, 'context': {'scope': 'room'}}
        self.manager.stop('claude', engines.EngineFailure('allowance', 1000))
        with patch.object(engines, 'run_claude', return_value={'result': 'Old answer.'}):
            server.engine_allowance_tick()
        with patch.object(server, 'officer_publication', return_value=dict(status='invalid', warnings=[])) as publish:
            out = self.read_engines()[1]
        publish.assert_called_once()
        self.assertNotIn('Old answer.', str(out))
        self.assertEqual(out['answer']['actions'], [])

    def test_background_answer_without_receipt_never_delivers_narrative(self):
        self.manager.completed_answer = (self.manager.generation, dict(text='Unverified private evidence.', actions=[{'type': 'room_filter'}]))
        out = self.read_engines()[1]
        self.assertNotIn('Unverified private evidence.', str(out))
        self.assertEqual(out['answer']['actions'], [])

    def test_manual_http_resume_records_only_its_final_published_fallback(self):
        first = self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance')))
        draft, fallback = 'UNPUBLISHED_RESUME_DRAFT', 'The fictional resumed answer could not be published.'

        def resume(*args, **kwargs):
            self.assertIn('without messaging or control tools', args[4])
            self.assertTrue({t['name'] for t in args[7]}.isdisjoint(
                {'relay_question', 'steer_agent', 'interrupt_agent', 'retry_unsent'}))
            self.assertIn('error', args[8]('relay_question', {'agent': 'Atlas', 'question': 'Must not send.'}))
            return {'result': draft}

        with patch.object(engines, 'run_claude', side_effect=resume) as run, \
                patch.object(server, 'officer_publish_answer', return_value=dict(text=fallback, actions=[], cites=[])):
            code, response = self.engine_handler('/officer/engines/retry', {'source': 'claude'}).engines_http('POST')
        self.assertEqual(code, 200)
        answer = response['answer']
        self.assertEqual(answer['request_id'], first['request_id'])
        self.assertEqual(answer['text'], fallback)
        self.assertNotIn('_history_publication', answer)
        self.assertNotIn('messages', answer); self.assertNotIn('controls', answer)
        entries = self.f.history.officer_conversation({'scope': 'room'})['entries']
        [recorded] = [entry for entry in entries if entry['request_id'] == first['request_id']]
        self.assertEqual(recorded['answer'], fallback)
        self.assertEqual(recorded['actions'], [])
        self.assertNotIn(draft, json.dumps(entries))
        run.assert_called_once()

    def test_automatic_memory_is_recorded_at_production_but_publication_waits_for_collection(self):
        first = self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
        draft = 'UNPUBLISHED_AUTOMATIC_RESUME_DRAFT'

        def resume(*args, **kwargs):
            self.assertIn('without messaging or control tools', args[4])
            self.assertTrue({t['name'] for t in args[7]}.isdisjoint(
                {'relay_question', 'steer_agent', 'interrupt_agent', 'retry_unsent'}))
            self.assertIn('error', args[8]('relay_question', {'agent': 'Atlas', 'question': 'Must not send.'}))
            return {'result': draft}

        with patch.object(engines, 'run_claude', side_effect=resume) as run, \
                patch.object(server, 'officer_publish_answer', wraps=server.officer_publish_answer) as publish, \
                patch.object(self.f.history, 'officer_finish', wraps=self.f.history.officer_finish) as finish:
            produced = server.engine_allowance_tick()
            self.assertIn(draft, produced['text'])
            self.assertIn('_history_publication', produced)
            before_delivery = self.f.history.officer_conversation({'scope': 'room'})['entries']
            [recorded] = [entry for entry in before_delivery if entry['request_id'] == first['request_id']]
            self.assertEqual(recorded['answer'], produced['text'])
            self.assertEqual(publish.call_count, 0, 'Producing conversation memory must not apply staged changes')
            self.assertEqual(finish.call_count, 0, 'The archive still finishes at delivery')
            with patch.object(server, 'officer_publication', return_value=dict(status='invalid', warnings=[])):
                code, response = self.read_engines()
            self.assertEqual(publish.call_count, 1, 'GET is the original publication boundary')
            self.assertEqual(finish.call_count, 1, 'GET records only the delivered result')
        self.assertEqual(code, 200)
        answer = response['answer']
        self.assertEqual(answer['request_id'], first['request_id'])
        self.assertEqual(answer['text'], 'The held answer could not be verified. Ask again.')
        self.assertNotIn('_history_publication', answer)
        self.assertNotIn('messages', answer); self.assertNotIn('controls', answer)
        entries = self.f.history.officer_conversation({'scope': 'room'})['entries']
        [recorded] = [entry for entry in entries if entry['request_id'] == first['request_id']]
        self.assertEqual(recorded['answer'], answer['text'])
        self.assertEqual(recorded['actions'], [])
        self.assertNotIn('answer', self.read_engines()[1])
        run.assert_called_once()

    def test_automatic_answer_is_conversation_memory_before_any_page_collects_it(self):
        first = self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
        words = 'The fictional parser needs a second fixture.'
        with patch.object(engines, 'run_claude', return_value={'result': words}):
            produced = server.engine_allowance_tick()
        self.assertIsNotNone(self.manager.completed_answer, 'No page has collected the result')
        [entry] = [item for item in self.f.history.officer_conversation({'scope': 'room'})['entries']
                   if item['request_id'] == first['request_id']]
        self.assertEqual(entry['answer'], produced['text'])
        self.f.now += 1
        def next_answer(*args, **kwargs):
            self.assertIn(words, args[5])
            return {'result': 'That parser fixture was the last answer.'}
        self.assertEqual(self.ask(next_answer)['text'], 'That parser fixture was the last answer.')

    def test_obsolete_background_answer_is_discarded(self):
        self.manager.completed_answer = (self.manager.generation - 1, dict(text='Obsolete answer.'))
        self.assertNotIn('answer', self.read_engines()[1])
        self.assertIsNone(self.manager.completed_answer)

    def test_background_run_can_be_superseded_by_owner_pick(self):
        self.manager.pending_question = {'turns': self.turns, 'context': {'scope': 'room'}}
        self.manager.stop('claude', engines.EngineFailure('allowance', 1000))
        selected = threading.Event()
        threads = []
        def run(*a, **kw):
            def pick():
                self.manager.select('claude', 'fictional-orbit', 'deep', server.save_engine_choice)
                selected.set()
            thread = threading.Thread(target=pick); threads.append(thread); thread.start()
            self.assertTrue(selected.wait(1), 'choice was locked during inference')
            return {'result': 'Obsolete answer.'}
        try:
            with patch.object(engines, 'run_claude', side_effect=run):
                out = server.engine_allowance_tick()
        finally:
            for thread in threads:
                thread.join(2)
        self.assertNotIn('Obsolete answer.', str(out))
        self.assertIsNone(self.manager.completed_answer)
        self.assertEqual(self.manager.choice['effort'], 'deep')

    def test_background_preparation_refuses_a_changed_generation(self):
        with patch.object(engines, 'run_claude', side_effect=AssertionError('obsolete run')):
            out = server.officer_ask(self.turns, context={'scope': 'room'},
                                     expected_engine_generation=self.manager.generation - 1)
        self.assertIn('choice changed', out['error'])
        with patch.object(server, 'ENGINE_CHOICE', None), patch.object(server, 'anthropic_call', side_effect=AssertionError('no paid fallback')):
            out = server.officer_ask(self.turns, context={'scope': 'room'},
                                     expected_engine_generation=self.manager.generation - 1)
        self.assertIn('choice changed', out['error'])

    def test_selection_generation_change_discards_output(self):
        def run(*args, **kwargs):
            self.manager.generation += 1
            return {'result': 'OLD GENERATION'}
        out = self.ask(run)
        self.assertNotIn('OLD GENERATION', str(out))
        self.assertEqual(out['actions'], [])

    def test_codex_selection_uses_codex_without_claude_or_api_fallback(self):
        self.manager.choice['source'] = 'codex'
        self.manager.providers['codex'] = self.provider
        with patch.object(engines, 'run_codex', return_value={'result': 'Fictional Codex answer.'}) as run:
            out = self.ask(lambda *a, **kw: self.fail('Claude started'))
        run.assert_called_once()
        self.assertEqual(out['engine'], 'codex')
        self.assertEqual(out['text'], 'Fictional Codex answer.')

    def test_late_old_generation_failure_does_not_stop_new_choice(self):
        def run(*args, **kwargs):
            self.manager.generation += 1
            raise engines.EngineFailure('provider_unavailable')
        out = self.ask(run)
        self.assertNotIn('claude', self.manager.stops)
        self.assertEqual(out['actions'], [])

    def test_api_routing_refuses_subscription_choice(self):
        # Use the actual routing function, not the older evidence fixture's stub.
        self.f.routing_patch.stop()
        with self.assertRaises(ValueError):
            server.officer_routing_snapshot()

    def test_preflight_failure_cannot_stop_concurrent_pick(self):
        attempted, selected = threading.Event(), threading.Event()
        worker = []
        def prepare(save, **kwargs):
            def pick():
                attempted.set()
                self.manager.select('api', 'fictional-orbit', 'steady', server.save_engine_choice)
                selected.set()
            thread = threading.Thread(target=pick); worker.append(thread); thread.start()
            self.assertTrue(attempted.wait(1))
            self.assertTrue(selected.wait(1), 'choice blocked on slow preflight')
            raise engines.EngineFailure('provider_unavailable')
        with patch.object(self.manager, 'prepare', side_effect=prepare):
            out = self.ask(lambda *a, **kw: self.fail('run after failed preflight'))
        worker[0].join(2)
        self.assertTrue(selected.is_set())
        self.assertIn('choice changed', out['error'])
        self.assertNotIn('claude', self.manager.stops)
        self.assertNotIn('api', self.manager.stops)
        self.assertEqual(self.manager.choice['source'], 'api')

    def test_http_owner_auth_state_choice_retry_and_run_key_boundary_without_socket(self):
        handler = server.H.__new__(server.H)
        handler.path = '/officer/engines'
        handler.host_ok = lambda: True
        handler.keyed = lambda value: value == 'fictional-owner'
        handler.owner_keyed = lambda: handler.keyed(handler.headers.get('X-Live-Room-Key', ''))
        handler.headers = {}
        handler.send = lambda code, body, *args: (code, body)
        self.assertEqual(handler.engines_http('GET')[0], 403)
        handler.headers = {'X-Live-Room-Key': 'fictional-owner'}
        status, raw = handler.engines_http('GET')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['sources']['claude']['state'], 'running')
        handler.path = '/officer/engines/choice'
        handler.body = lambda: dict(source='claude', model='fictional-orbit', effort='deep')
        self.assertEqual(handler.engines_http('POST')[0], 200)
        self.assertEqual(self.manager.choice['effort'], 'deep')
        self.manager.stop('claude', engines.EngineFailure('allowance'))
        handler.path = '/officer/engines/retry'
        handler.body = lambda: dict(source='claude')
        self.assertEqual(handler.engines_http('POST')[0], 200)
        self.assertNotIn('claude', self.manager.stops)
        handler.path = '/officer/engine-tool'
        handler.body = lambda: dict(run_id='fictional-run', generation=1, method='tools/list', params={})
        self.assertEqual(handler.engine_tool_http()[0], 403)

    def engine_handler(self, route, body):
        handler = server.H.__new__(server.H)
        handler.path = route
        handler.host_ok = lambda: True
        handler.keyed = lambda value: True
        handler.owner_keyed = lambda: True
        handler.headers = {}
        handler.body = lambda: body
        handler.send = lambda code, raw, *a: (code, json.loads(raw))
        return handler

    def test_retry_waits_for_probe_and_rechecks_instead_of_losing_click(self):
        self.manager.stop('claude', engines.EngineFailure('allowance'))
        handler = self.engine_handler('/officer/engines/retry', {'source': 'claude'})
        entered, finished = threading.Event(), threading.Event()
        acquire = self.manager._acquire_probe
        def observe(source, wait):
            entered.set()
            return acquire(source, wait)
        results = []
        def request():
            try:
                results.append(handler.engines_http('POST'))
            finally:
                finished.set()
        self.manager.probes['claude'].acquire()
        with patch.object(self.manager, '_acquire_probe', side_effect=observe):
            worker = threading.Thread(target=request)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertFalse(finished.wait(.05))
            finally:
                self.manager.probes['claude'].release()
                worker.join(3)
        self.assertTrue(finished.is_set())
        self.assertEqual(results[0][0], 200)
        self.assertNotIn('claude', self.manager.stops)
        self.provider.check.assert_called_once()

    def test_retry_and_select_report_bounded_busy_without_changing_state(self):
        self.manager.stop('claude', engines.EngineFailure('allowance'))
        original = copy.deepcopy(self.manager.choice)
        for route, body in (('/officer/engines/retry', {'source': 'claude'}),
                            ('/officer/engines/choice', dict(source='claude', model='fictional-orbit', effort='deep'))):
            with self.subTest(route=route), patch.object(engines, 'PROBE_WAIT', .02):
                with self.manager.probes['claude']:
                    start = time.monotonic()
                    status, out = self.engine_handler(route, body).engines_http('POST')
                    self.assertLess(time.monotonic() - start, .5)
                self.assertEqual(status, 503)
                self.assertEqual(out, {'error': 'Busy, try again in a moment.'})
                self.assertEqual(self.manager.choice, original)
                self.assertEqual(self.manager.stops['claude']['reason_code'], 'allowance')
        self.provider.check.assert_not_called()

    def test_history_delete_clears_held_question_immediately(self):
        self.ask(lambda *a, **kw: (_ for _ in ()).throw(engines.EngineFailure('allowance', 900)))
        handler = self.engine_handler('/history/delete', {'all': True})
        with patch.object(server, 'history_arm'):
            self.assertEqual(handler.history_http('POST')[0], 200)
        self.assertIsNone(self.manager.pending_question)
        with patch.object(engines, 'run_claude') as run:
            self.engine_handler('/officer/engines/retry', {'source': 'claude'}).engines_http('POST')
        run.assert_not_called()

    def test_explicit_retry_resumes_held_question_and_returns_answer(self):
        self.manager.pending_question = {'turns': self.turns, 'context': {'scope': 'room'}}
        self.manager.stop('claude', engines.EngineFailure('allowance'))
        handler = server.H.__new__(server.H)
        handler.path = '/officer/engines/retry'
        handler.host_ok = lambda: True
        handler.keyed = lambda value: value == 'fictional-owner'
        handler.owner_keyed = lambda: handler.keyed(handler.headers.get('X-Live-Room-Key', ''))
        handler.headers = {'X-Live-Room-Key': 'fictional-owner'}
        handler.body = lambda: {'source': 'claude'}
        handler.send = lambda code, body, *a: (code, json.loads(body))
        with patch.object(engines, 'run_claude', return_value={'result': 'The held fictional answer.'}), \
             patch.object(server, 'anthropic_call', side_effect=AssertionError('no API fallback')):
            code, out = handler.engines_http('POST')
        self.assertEqual(code, 200)
        self.assertEqual(out['answer']['text'], 'The held fictional answer.')
        self.assertFalse(out['pending_question'])
        self.assertIsNone(self.manager.pending_question)

    def test_api_choice_effort_options_and_notice_use_same_publication_path(self):
        self.manager.choice.update(source='api', notice='The effort is now steady.')
        self.f.routing_patch.stop()
        with patch.object(server, 'OFFICER_CATALOG', dict(key=server.officer_model_key(), at=time.monotonic(), models=[dict(rows()[0], low_effort=False)])):
            snapshot = server.officer_routing_snapshot().qa
            self.assertEqual(server.officer_request_options(snapshot)['output_config']['effort'], 'steady')
            def answer(body, **kwargs):
                self.assertIn('You are running on "Orbit" at "Steady" effort.', body['system'].splitlines())
                return evidence_fixtures.message([{'type': 'text', 'text': 'Fictional API answer.'}], 'end_turn')
            first = server.officer_ask(self.turns, call=answer, context={'scope': 'room'})
            second = server.officer_ask(self.turns, call=answer, context={'scope': 'room'})
        self.assertTrue(first['text'].startswith('The effort is now steady.'), first)
        self.assertNotIn('effort is now', second['text'])

    def test_api_answer_identifies_the_model_and_effort_after_a_switch(self):
        self.f.routing_patch.stop()
        models = [dict(rows()[0], low_effort=True),
                  dict(engines.model_row('fictional-lark', 'Lark', []), low_effort=False)]
        received = []
        def answer(body, **kwargs):
            received.append(body['system'].splitlines())
            return evidence_fixtures.message([{'type': 'text', 'text': 'Fictional API answer.'}], 'end_turn')
        with patch.object(server, 'OFFICER_CATALOG', dict(key=server.officer_model_key(), models=models)):
            for model, request_id in (('fictional-orbit', '25ee7468-46f6-4f62-bbc7-6342b366a64b'),
                                      ('fictional-lark', '62f102aa-ee35-49a6-8155-8664b68ca7a1')):
                with patch.object(server, 'ENGINE_CHOICE', None), patch.object(server, 'OFFICER_MODEL', model):
                    server.officer_ask(self.turns, call=answer, request_id=request_id, context={'scope': 'room'})
        self.assertEqual([[line for line in system if line.startswith('You are running on')] for system in received],
                         [['You are running on "Orbit" at "Low" effort.'],
                          ['You are running on "Lark" at "Automatic" effort.']])


class EngineSocketTests(unittest.TestCase):
    def test_fake_engine_stdio_mcp_to_local_server(self):
        # Deliberately fails if socket binding is forbidden, so the report names
        # the unverified transport test rather than disguising it as passed.
        with tempfile.TemporaryDirectory() as directory:
            srv = server.Server(('127.0.0.1', 0), server.H)
            try:
                port = srv.server_address[1]
                keys = engines.RunKeys(lambda: 1)
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                provider = engines.Provider('claude', fake_program(directory), directory, data_folder=directory)
                with patch.object(server, 'PORT', port), patch.object(server, 'ENGINE_KEYS', keys):
                    out = engines.run_claude(provider, keys, 1, dict(model='fictional-orbit', effort=None), 'Fictional instructions.',
                                            'mcp', {}, [TOOL], lambda *a: {'ok': True}, port=port, timeout=5)
                self.assertEqual(out['result'], 'Fictional answer.')
            finally:
                srv.shutdown(); srv.server_close()


if __name__ == '__main__':
    unittest.main()
