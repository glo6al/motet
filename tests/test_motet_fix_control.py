"""Durable fix-loop proofs with fictional reports and explicit outside effects.

The controller uses its real SQLite store. Provider behavior is scripted; no
native provider, owner setup or remote host is accessed. One integration case
uses real Git against throwaway local bare repositories.
"""
import copy
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_fix_control as control
import motet_fix_git as git_backend
from motet_fix_agents import AgentError
from motet_fix_store import Store
import private_storage

D = 'a' * 40
S = 'b' * 40
S2 = 'c' * 40
S3 = 'd' * 40
WAIT = 20


def ident():
    return str(uuid.uuid4())


class FakeConfig:
    def __init__(self, path):
        self.path = str(path)

    def folder(self):
        return self.path

    def private_names(self, path):
        if path != self.path:
            raise ValueError('Fictional choice changed')
        return []

    def status(self):
        return {'selection': {'folderId': 'f' * 64} if self.path else None,
                'folders': [], 'error': None}

    def choose(self, data):
        if data == {'folderId': None}:
            self.path = None


class FakeGit:
    def __init__(self, root, trace):
        self.root, self.trace = Path(root), trace
        self.current_base = D
        self.tip = S
        self.parent_matches = True
        self.binding = {'U': 'fictional-local-origin', 'helpers': []}
        self.push_result = 'merged'
        self.landed_result = None
        self.scan_error = None
        self.export_error = None
        self.push_calls = []
        self.deleted = []
        self.handed_base = None

    def bind(self, folder):
        self.trace.append(('bind', str(folder)))
        return copy.deepcopy(self.binding)

    def base(self, binding):
        self.trace.append(('base', self.current_base))
        return self.current_base

    def make_fix(self, report_id, base):
        folder = self.root / ('motet-fix-' + report_id)
        private_storage.make_private_folder(str(folder))
        self.trace.append(('make_fix', str(folder), base))
        return folder

    def take_in(self, folder, report_id, commit, binding):
        self.trace.append(('take_in', commit))
        if commit != self.tip:
            raise git_backend.GitError('fix_folder')
        return {'S': commit, 'D': self.current_base, 'parent_matches': self.parent_matches,
                'message': 'A fictional change\nFixture <fixture@example.invalid>',
                'diff': 'A fictional exact diff.'}

    def place_base(self, folder, base):
        self.handed_base = base
        self.trace.append(('place_base', str(folder), base))

    def export_review(self, commit):
        self.trace.append(('export', commit))
        if self.export_error:
            raise self.export_error
        folder = self.root / ('motet-review-' + ident())
        private_storage.make_private_folder(str(folder))
        return folder

    def scan_review(self, base, commit, export, code_folder):
        self.trace.append(('scan', base, commit, str(export)))
        if self.scan_error:
            raise self.scan_error

    def discard_export(self, path):
        self.trace.append(('discard_export', str(path)))

    def push(self, binding, base, commit):
        self.push_calls.append((copy.deepcopy(binding), base, commit))
        self.trace.append(('push', base, commit))
        return self.push_result

    def landed(self, binding, commit):
        self.trace.append(('landed', commit))
        return self.landed_result

    def discard_fix(self, path):
        self.deleted.append(str(path))
        self.trace.append(('discard_fix', str(path)))


class FakeAgents:
    def __init__(self, trace):
        self.trace = trace
        self.run_id, self.agent_id = ident(), 'c:' + ident()
        self.prepared = {}
        self.attempts = {}
        self.open_calls = []
        self.enqueue_calls = []
        self.review_calls = []
        self.stop_calls = []
        self.remove_calls = []
        self.folder = None
        self.occupied_override = None
        self.on_open = None
        self.crash_after_open = False
        self.open_entered = threading.Event()
        self.open_release = None
        self.review_entered = threading.Event()
        self.review_cancelled = threading.Event()
        self.block_review = False
        self.verdicts = ['GO']
        self.stop_confirmed = True
        self.enqueue_mode = 'queued'
        self.reported_run_id = None
        self.status_error = False
        self.snapshot = {'run_id': self.run_id, 'agent': self.agent_id,
                         'state': 'ready', 'occupied': False, 'stopped': False, 'messages': []}

    def occupied(self):
        return self.occupied_override if self.occupied_override is not None else int(self.snapshot['occupied'])

    def register(self, folder):
        self.folder = str(folder)
        self.trace.append(('register', str(folder)))
        return {'folderId': 'f' * 64, 'folderRevision': 'e' * 64}

    def prepare(self, selection):
        value = dict(selection, requestId=ident(), provider='claude_code', mode='work')
        self.prepared[value['requestId']] = copy.deepcopy(value)
        self.trace.append(('prepare', value['requestId']))
        return value

    def open(self, prepared, text):
        self.open_calls.append(prepared['requestId'])
        self.trace.append(('open', prepared['requestId']))
        if self.on_open:
            self.on_open(prepared, text)
        self.open_entered.set()
        if self.open_release is not None:
            if not self.open_release.wait(WAIT):
                raise AssertionError('Fictional open gate was never released')
        value = {'request_id': prepared['requestId'], 'attempt_id': ident(),
                 'run_id': self.run_id, 'agent': self.agent_id, 'state': 'created', 'raw': {}}
        self.attempts[prepared['requestId']] = value
        self.snapshot['occupied'] = True
        if self.crash_after_open:
            self.crash_after_open = False
            raise SystemExit('Fictional process ended after open')
        return copy.deepcopy(value)

    def attempt(self, request_id, attempt_id=None):
        self.trace.append(('attempt', request_id))
        if request_id in self.attempts:
            return copy.deepcopy(self.attempts[request_id])
        return {'request_id': request_id, 'run_id': None, 'state': 'prepared', 'raw': {'status': 'prepared'}}

    def status(self, run_id):
        self.trace.append(('status', run_id))
        if run_id != self.run_id:
            raise AssertionError('Wrong fictional run')
        if self.status_error:
            raise OSError('Fictional status unavailable')
        value = copy.deepcopy(self.snapshot)
        if self.reported_run_id:
            value['run_id'] = self.reported_run_id
        return value

    def message(self, *, reply='', state='completed', truncated=False, run_id=None,
                accepted=None, never_dispatched=False, message_id=None):
        value = {'id': message_id or ident(), 'run_id': run_id or self.run_id,
                 'state': state, 'reply': reply, 'reply_truncated': truncated,
                 'accepted': state in ('queued', 'dispatching', 'delivered', 'completed') if accepted is None else accepted,
                 'never_dispatched': never_dispatched}
        self.snapshot['messages'].append(value)
        return value

    def enqueue(self, run_id, message_id, text):
        if run_id != self.run_id:
            raise AssertionError('Wrong fictional recipient')
        self.trace.append(('enqueue', message_id, text))
        self.enqueue_calls.append((run_id, message_id, text))
        if self.enqueue_mode != 'missing':
            self.message(state=self.enqueue_mode if self.enqueue_mode != 'accepted_then_error' else 'queued',
                         message_id=message_id)
        if self.enqueue_mode in ('missing', 'accepted_then_error'):
            raise OSError('Fictional response lost')
        return {'state': self.enqueue_mode}

    def review(self, export, prompt, cancel, *, on_start=None):
        self.trace.append(('review', str(export)))
        self.review_calls.append({'export': str(export), 'prompt': prompt})
        if on_start:
            on_start(ident())
        self.review_entered.set()
        if self.block_review:
            if not cancel.wait(WAIT):
                raise AssertionError('Review was not cancelled through its event')
            self.review_cancelled.set()
        verdict = self.verdicts[min(len(self.review_calls) - 1, len(self.verdicts) - 1)]
        return {'verdict': verdict, 'findings': 'A fictional finding.' if verdict == 'NO-GO' else '',
                'text': 'VERDICT: ' + verdict}

    def stop(self, run_id, op_id, agent=None):
        if run_id != self.run_id:
            raise AssertionError('Wrong fictional run stopped')
        self.stop_calls.append((run_id, op_id))
        self.trace.append(('stop', run_id))
        self.snapshot['stopped'] = True
        if self.stop_confirmed:
            self.snapshot['occupied'] = False
        return {'confirmed': self.stop_confirmed, 'occupied': self.snapshot['occupied'], 'state': 'exited'}

    def remove_folder(self, selection):
        self.remove_calls.append(copy.deepcopy(selection))
        self.trace.append(('remove_folder', selection['folderId']))
        return {'removed': True}


class ControlFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.state = self.root / 'private-state'; private_storage.make_private_folder(str(self.state))
        self.trace = []
        self.clock = [1000.0]
        self.store = Store(self.state / 'reports.sqlite3', code_folder='fictional-code')
        self.addCleanup(self.store.close)
        self.config = FakeConfig(self.root / 'fictional-code')
        self.git = FakeGit(self.root, self.trace)
        self.agents = FakeAgents(self.trace)
        self.services = []
        self.service = self.new_service()
        self.report = self.add_report()

    def new_service(self):
        service = control.Service(self.store, self.config, self.git, self.agents,
            version='0.0.0', path_pattern=re.compile(r'(?!)'), clock=lambda: self.clock[0])
        self.services.append(service); self.addCleanup(service.close)
        return service

    def add_report(self, answer=None):
        return self.store.admit_owner(answer or ident(),
            {'what': 'A fictional button fails.', 'steps': 'Press the example button.', 'area': 'Stage'},
            version='0.0.0')['report']

    def row(self, report=None):
        report_id = (report or self.report)['id']
        with self.store._transaction():
            return self.store._get(report_id)

    def join_tasks(self, service=None):
        service = service or self.service
        with service.lock:
            tasks = list(service.tasks.values())
        for task in tasks:
            task['thread'].join(WAIT)
            self.assertFalse(task['thread'].is_alive(), 'An owned fix task did not finish')

    def pump(self, predicate, *, steps=24):
        for _ in range(steps):
            self.service.tick()
            self.join_tasks()
            if predicate(self.row()):
                return self.row()
        self.fail('Fix loop did not reach expected state: ' + repr(self.row()))

    def start_fix(self):
        op = ident(); self.service.fix(self.report['id'], op)
        self.pump(lambda row: row['state'] == 'fixing')
        return op

    def ready(self, commit=S):
        if self.row()['state'] == 'open': self.start_fix()
        if isinstance(self.git, FakeGit): self.git.tip = commit
        self.agents.message(reply='MOTET_FIX_READY ' + commit)
        return self.pump(lambda row: row['state'] == 'ready' and row['fix'].get('phase') == 'ready')

    def pending_message(self, *, message=None):
        self.start_fix()
        row = self.row(); message_id = ident()
        self.store.reserve_effect(row['id'], message_id, 'message',
            {'run_id': self.agents.run_id, 'text': 'A fictional rebase message.', 'D': D},
            states={'fixing'}, guards={'token': row['fix']['token']},
            patch={'pending_message': message_id, 'phase': 'message_reserved'})
        if message is not None:
            self.agents.message(message_id=message_id, **message)
        return message_id


class ControlTests(ControlFixture):
    def test_no_effect_before_fix_click_and_each_click_replay_starts_one_chat(self):
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.trace, [])
        self.assertEqual(self.row()['state'], 'open')
        op = self.start_fix()
        self.service.fix(self.report['id'], op)
        self.service.tick(); self.join_tasks()
        self.assertEqual(len(self.agents.open_calls), 1)
        self.assertEqual(len([x for x in self.trace if x[0] == 'prepare']), 1)
        self.assertEqual(self.git.push_calls, [])

    def test_capacity_and_single_active_fix_refuse_without_consuming_open_report(self):
        self.agents.occupied_override = 4
        with self.assertRaisesRegex(control.FixError, 'Four chats'):
            self.service.fix(self.report['id'], ident())
        self.assertEqual(self.row()['state'], 'open')
        self.agents.occupied_override = None
        self.start_fix()
        other = self.add_report()
        with self.assertRaisesRegex(control.FixError, 'Another fix'):
            self.service.fix(other['id'], ident())
        self.assertEqual(self.row(other)['state'], 'open')
        self.assertEqual(len(self.agents.open_calls), 1)

    def test_no_folder_hides_reports_and_refuses_a_new_fix(self):
        self.config.path = None
        self.assertEqual(self.service.status()['reports'], [])
        with self.assertRaisesRegex(control.FixError, 'No code folder'):
            self.service.fix(self.report['id'], ident())
        self.assertEqual(self.row()['state'], 'open')
        self.assertEqual(self.trace, [])

    def test_prepared_request_and_exact_brief_are_durable_before_open(self):
        observed = []
        def opening(prepared, text):
            fix = self.row()['fix']
            self.assertEqual(fix['phase'], 'open_reserved')
            self.assertEqual(fix['prepared']['requestId'], prepared['requestId'])
            self.assertEqual(fix['brief'], text)
            self.assertLessEqual(len(text), 8000)
            self.assertIn(D, text)
            self.assertIn('MOTET_FIX_READY', text)
            observed.append(True)
        self.agents.on_open = opening
        self.start_fix()
        self.assertEqual(observed, [True])
        self.assertLess([x[0] for x in self.trace].index('prepare'), [x[0] for x in self.trace].index('open'))

    def test_crash_after_open_recovers_the_existing_attempt_without_opening_again(self):
        self.agents.crash_after_open = True
        self.service.fix(self.report['id'], ident()); self.service.tick(); self.join_tasks()
        self.assertEqual(self.row()['state'], 'starting')
        prepared = self.row()['fix']['prepared']['requestId']
        self.service.close(); self.service = self.new_service()
        self.pump(lambda row: row['state'] == 'fixing')
        self.assertEqual(self.agents.open_calls, [prepared])
        self.assertEqual(self.row()['fix']['run_id'], self.agents.run_id)

    def test_reboot_with_a_missing_temp_folder_stops_a_waiting_fix(self):
        import shutil
        self.start_fix()
        self.service.close()
        shutil.rmtree(self.agents.folder)
        self.service = self.new_service()
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.row()['state'], 'stopped')
        self.assertEqual(self.row()['fix']['reason'], control.REASONS['folder'])
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.git.push_calls, [])
        self.service.tick(); self.join_tasks()
        self.assertTrue(self.agents.stop_calls)

    def test_final_receipt_binding_truncation_and_marker_position_are_required(self):
        self.start_fix()
        cases = (
            {'reply': 'MOTET_FIX_READY ' + S, 'state': 'delivered'},
            {'reply': 'MOTET_FIX_READY ' + S, 'truncated': True},
            {'reply': 'MOTET_FIX_READY ' + S + '\nMore prose.'},
            {'reply': 'MOTET_FIX_READY not-a-commit'},
            {'reply': 'MOTET_FIX_READY ' + S, 'run_id': ident()},
        )
        for case in cases:
            self.agents.message(**case)
            self.service.tick(); self.join_tasks()
            self.assertEqual(self.row()['state'], 'fixing')
            self.assertEqual(self.agents.review_calls, [])
        valid = self.agents.message(reply='MOTET_FIX_READY ' + S, state='delivered')
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.agents.review_calls, [])
        valid['state'] = 'completed'; valid['accepted'] = True
        self.pump(lambda row: row['state'] == 'ready')
        self.service.tick(); self.join_tasks()
        self.assertEqual(len(self.agents.review_calls), 1)

    def test_status_for_another_run_cannot_supply_a_marker(self):
        self.start_fix(); self.agents.message(reply='MOTET_FIX_READY ' + S)
        self.agents.reported_run_id = ident()
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.row()['state'], 'fixing')

    def test_valid_marker_with_a_wrong_fetched_tip_cannot_enter_review(self):
        self.start_fix(); self.agents.message(reply='MOTET_FIX_READY ' + S2)
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.git.push_calls, [])
        self.assertNotEqual(self.row()['state'], 'ready')

    def test_wrong_parent_hands_off_fresh_base_before_message_and_costs_no_round(self):
        self.start_fix(); self.git.parent_matches = False; self.git.current_base = 'e' * 40
        self.agents.message(reply='MOTET_FIX_READY ' + S)
        self.pump(lambda row: bool(self.agents.enqueue_calls))
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.row()['fix']['round'], 0)
        self.assertEqual(self.git.handed_base, self.git.current_base)
        kinds = [x[0] for x in self.trace]
        self.assertLess(kinds.index('place_base'), kinds.index('enqueue'))
        self.assertIn(self.git.current_base, self.agents.enqueue_calls[0][2])
        self.assertNotIn('MOTET_FIX_READY ' + S, self.agents.enqueue_calls[0][2])

    def test_transient_initial_bind_read_retries_without_starting_another_chat(self):
        self.service.fix(self.report['id'], ident())
        token = self.row()['fix']['token']
        with patch.object(self.git, 'bind', side_effect=git_backend.GitError('repository')) as failed:
            self.service.tick(); self.join_tasks()
            row = self.row()
            self.assertEqual(failed.call_count, 1)
            self.service.tick(); self.join_tasks()
            self.assertEqual(failed.call_count, 1, 'A transient read must wait for a later pass')
            self.assertEqual(row['state'], 'starting')
            self.assertEqual(row['fix']['phase'], 'reserved')
            self.assertEqual(row['fix']['token'], token)
            self.assertEqual(row['fix']['round'], 0)
            self.assertNotIn('reason', row['fix'])
            self.assertEqual(self.agents.open_calls, [])
        self.clock[0] += 2
        self.pump(lambda row: row['state'] == 'fixing')
        self.service.tick(); self.join_tasks()
        self.assertEqual(len(self.agents.open_calls), 1)
        self.assertEqual(len([step for step in self.trace if step[0] == 'make_fix']), 1)
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.git.push_calls, [])

    def test_transient_initial_base_race_retries_the_binding_phase(self):
        self.service.fix(self.report['id'], ident())
        with patch.object(self.git, 'base', side_effect=git_backend.GitError('base_moved')) as failed:
            self.service.tick(); self.join_tasks()
            row = self.row()
            self.assertEqual(failed.call_count, 1)
            self.service.tick(); self.join_tasks()
            self.assertEqual(failed.call_count, 1, 'A transient read must wait for a later pass')
            self.assertEqual(row['state'], 'starting')
            self.assertEqual(row['fix']['phase'], 'binding')
            self.assertEqual(row['fix']['binding'], self.git.binding)
            self.assertEqual(row['fix']['round'], 0)
            self.assertNotIn('reason', row['fix'])
            self.assertEqual(self.agents.open_calls, [])
        self.clock[0] += 2
        self.pump(lambda row: row['state'] == 'fixing')
        self.assertEqual(self.row()['fix']['B'], D)
        self.assertEqual(self.row()['fix']['binding'], self.git.binding)
        self.assertEqual(len(self.agents.open_calls), 1)
        self.assertEqual(len([step for step in self.trace if step[0] == 'make_fix']), 1)

    def _assert_startup_service_retry(self, method, phase):
        from motet_fix_agents import AgentError
        self.service.fix(self.report['id'], ident())
        with patch.object(self.agents, method, side_effect=AgentError('agent_unavailable')) as failed:
            for attempt in range(3):
                self.service.tick(); self.join_tasks()
                row = self.row()
                self.assertEqual(row['state'], 'starting')
                self.assertEqual(row['fix']['phase'], phase)
                self.assertNotIn('reason', row['fix'])
                self.assertEqual(failed.call_count, attempt + 1)
                self.clock[0] += 2
            self.assertEqual(self.agents.open_calls, [])
            self.assertEqual(len([step for step in self.trace if step[0] == 'make_fix']), 1)
        self.pump(lambda row: row['state'] == 'fixing')
        self.assertEqual(len(self.agents.open_calls), 1)
        self.assertEqual(len([step for step in self.trace if step[0] == 'make_fix']), 1)

    def test_registration_failure_retains_starting_and_reuses_its_folder(self):
        self._assert_startup_service_retry('register', 'folder_created')

    def test_preparation_failure_retains_starting_and_reuses_its_selection(self):
        self._assert_startup_service_retry('prepare', 'registered')

    def test_starting_stop_and_dismiss_beat_late_register_and_prepare_results(self):
        from motet_fix_agents import AgentError
        cases = [(method, action) for method in ('register', 'prepare')
                 for action in ('stop', 'dismiss')]
        for index, (method, action) in enumerate(cases):
            with self.subTest(method=method, action=action):
                if index:
                    self.report = self.add_report()
                entered, release = threading.Event(), threading.Event()
                original = getattr(self.agents, method)
                def delayed(*args):
                    entered.set()
                    if not release.wait(WAIT):
                        raise AssertionError('Startup result was never released')
                    return original(*args)
                self.service.fix(self.report['id'], ident())
                with patch.object(self.agents, method, side_effect=AgentError('agent_unavailable')):
                    self.service.tick(); self.join_tasks()
                self.assertEqual(self.row()['state'], 'starting')
                self.clock[0] += 2
                with patch.object(self.agents, method, side_effect=delayed):
                    self.service.tick()
                    try:
                        self.assertTrue(entered.wait(WAIT), 'Startup did not reach its gate')
                        self.assertEqual(self.row()['state'], 'starting')
                        if action == 'dismiss':
                            self.service.dismiss(self.report['id'], ident())
                        else:
                            # The same durable Stop record the managed-stop
                            # observer writes; no native run exists this early.
                            self.store.stop(self.report['id'], ident())
                        expected = 'dismissed' if action == 'dismiss' else 'stopped'
                        self.assertEqual(self.row()['state'], expected)
                        self.service.tick()
                        removed_while_blocked = len(self.agents.remove_calls)
                    finally:
                        release.set()
                        self.join_tasks()
                self.clock[0] += 5
                self.service.tick(); self.join_tasks()
                self.assertEqual(self.row()['state'], expected)
                self.assertEqual(self.agents.open_calls, [])
                self.assertEqual(self.agents.attempts, {})
                self.assertEqual(self.agents.review_calls, [])
                self.assertEqual(self.git.push_calls, [])
                self.assertGreater(len(self.agents.remove_calls), removed_while_blocked,
                                   'Late selection must be removed')

    def test_transient_take_in_read_keeps_receipt_and_retries_once(self):
        self.start_fix()
        before = self.row()['fix']
        receipt = self.agents.message(reply='MOTET_FIX_READY ' + S)
        with patch.object(self.git, 'take_in', side_effect=git_backend.GitError('repository')) as failed:
            self.service.tick(); self.join_tasks()
            row = self.row()
            self.assertEqual(failed.call_count, 1)
            self.service.tick(); self.join_tasks()
            self.assertEqual(failed.call_count, 1, 'A transient read must wait for a later pass')
            self.assertEqual(row['state'], 'fixing')
            self.assertEqual(row['fix']['phase'], 'take_in')
            self.assertEqual(row['fix']['marker'], S)
            self.assertEqual(row['fix']['binding'], before['binding'])
            self.assertEqual(row['fix']['round'], 0)
            self.assertTrue(self.store.event_seen('receipt', self.agents.run_id + ':' + receipt['id']))
            self.assertEqual(self.agents.review_calls, [])
        self.clock[0] += 2
        self.pump(lambda row: row['state'] == 'ready')
        self.service.tick(); self.join_tasks()
        self.assertEqual(len(self.agents.open_calls), 1)
        self.assertEqual(len(self.agents.review_calls), 1)
        self.assertEqual(self.row()['fix']['round'], 1)
        self.assertEqual(self.agents.enqueue_calls, [])
        self.assertEqual(self.git.push_calls, [])

    def test_transient_rebase_base_read_keeps_handoff_and_costs_no_round(self):
        self.start_fix()
        self.git.parent_matches = False
        self.git.current_base = 'e' * 40
        binding = self.row()['fix']['binding']
        self.agents.message(reply='MOTET_FIX_READY ' + S)
        with patch.object(self.git, 'base', side_effect=git_backend.GitError('repository')) as failed:
            self.service.tick(); self.join_tasks()
            row = self.row()
            self.assertEqual(failed.call_count, 1)
            self.service.tick(); self.join_tasks()
            self.assertEqual(failed.call_count, 1, 'A transient read must wait for a later pass')
            self.assertEqual(row['state'], 'fixing')
            self.assertEqual(row['fix']['phase'], 'rebase_message')
            self.assertEqual(row['fix']['binding'], binding)
            self.assertEqual(row['fix']['round'], 0)
            self.assertEqual(self.agents.enqueue_calls, [])
        self.clock[0] += 2
        self.pump(lambda row: row['fix'].get('phase') == 'waiting')
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.git.handed_base, self.git.current_base)
        self.assertEqual(len(self.agents.enqueue_calls), 1)
        self.assertEqual(len(self.agents.open_calls), 1)
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.row()['fix']['round'], 0)
        self.assertEqual(self.git.push_calls, [])

    def test_transient_rebase_fetch_race_keeps_handoff_and_sends_one_message(self):
        self.start_fix()
        self.git.parent_matches = False
        self.git.current_base = 'e' * 40
        self.agents.message(reply='MOTET_FIX_READY ' + S)
        with patch.object(self.git, 'place_base', side_effect=git_backend.GitError('base_moved')) as failed:
            self.service.tick(); self.join_tasks()
            row = self.row()
            self.assertEqual(failed.call_count, 1)
            self.service.tick(); self.join_tasks()
            self.assertEqual(failed.call_count, 1, 'A transient read must wait for a later pass')
            self.assertEqual(row['state'], 'fixing')
            self.assertEqual(row['fix']['phase'], 'rebase_message')
            self.assertEqual(row['fix']['round'], 0)
            self.assertEqual(self.agents.enqueue_calls, [])
        self.clock[0] += 2
        self.pump(lambda row: row['fix'].get('phase') == 'waiting')
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.git.handed_base, self.git.current_base)
        self.assertEqual(len(self.agents.enqueue_calls), 1)
        self.assertEqual(len(self.agents.open_calls), 1)
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.git.push_calls, [])

    def test_too_large_take_in_uses_the_review_export_stop_reason(self):
        self.start_fix()
        self.agents.message(reply='MOTET_FIX_READY ' + S)
        with patch.object(self.git, 'take_in', side_effect=git_backend.GitError('too_large')):
            row = self.pump(lambda row: row['state'] == 'stopped')
        self.assertEqual(row['fix']['reason'], "The fix can't be shown to the reviewer.")
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.git.push_calls, [])

    def test_too_large_prompt_uses_the_review_export_stop_reason(self):
        self.start_fix()
        self.agents.message(reply='MOTET_FIX_READY ' + S)
        with patch.object(control, 'build_review_prompt', side_effect=AgentError('review_too_large')):
            row = self.pump(lambda row: row['state'] == 'stopped')
        self.assertEqual(row['fix']['reason'], "The fix can't be shown to the reviewer.")
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.git.push_calls, [])

    def test_background_folder_validator_retries_after_failure_until_closing(self):
        with patch.object(self.config, 'status', side_effect=[OSError('Fictional offline start'), {}]) as status, \
                patch.object(self.service.closing, 'wait', side_effect=[False, True]) as wait:
            self.service._validate_setting()
        self.assertEqual(status.call_count, 2)
        self.assertEqual(wait.call_args_list, [unittest.mock.call(self.service.interval)] * 2)

    def test_export_and_both_scans_precede_review_and_privacy_failure_never_launches(self):
        self.ready()
        kinds = [x[0] for x in self.trace]
        self.assertLess(kinds.index('export'), kinds.index('scan'))
        self.assertLess(kinds.index('scan'), kinds.index('review'))
        self.assertIn('A fictional change', self.agents.review_calls[0]['prompt'])
        self.assertEqual(self.git.push_calls, [])

    def test_privacy_failure_stops_before_review_or_push(self):
        self.start_fix(); self.git.scan_error = git_backend.GitError('scan')
        self.agents.message(reply='MOTET_FIX_READY ' + S)
        row = self.pump(lambda row: row['state'] == 'stopped')
        self.assertEqual(row['fix']['reason'], control.REASONS['privacy'])
        self.assertEqual(self.agents.review_calls, [])
        self.assertEqual(self.git.push_calls, [])

    def test_only_exact_reviewed_commit_can_merge_and_replay_pushes_once(self):
        with self.assertRaises(control.FixError): self.service.merge(self.report['id'], S, ident())
        self.ready()
        with self.assertRaises(control.FixError): self.service.merge(self.report['id'], S2, ident())
        op = ident(); self.service.merge(self.report['id'], S, op)
        self.pump(lambda row: row['state'] == 'merged')
        self.service.merge(self.report['id'], S, op)
        self.service.tick(); self.join_tasks()
        self.assertEqual([(d, s) for _, d, s in self.git.push_calls], [(D, S)])
        with self.assertRaises(control.FixError): self.service.merge(self.report['id'], S2, op)
        self.assertEqual(len(self.git.push_calls), 1)
        self.assertEqual(self.row()['state'], 'merged')

    def test_merge_reservation_atomically_rejects_a_newer_reviewed_commit(self):
        self.ready()
        original = self.store.reserve
        reached, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        errors, accepted = [], []
        merge_op = ident()
        def paused_reserve(*args, **kwargs):
            if kwargs.get('state') == 'merging':
                reached.set()
                if not release.wait(WAIT):
                    raise AssertionError('Merge reservation gate was not released')
            return original(*args, **kwargs)
        def merge():
            try:
                accepted.append(self.service.merge(self.report['id'], S, merge_op))
            except Exception as error:
                errors.append(error)
        with patch.object(self.store, 'reserve', side_effect=paused_reserve):
            thread = threading.Thread(target=merge, daemon=True)
            thread.start()
            try:
                self.assertTrue(reached.wait(WAIT), 'Merge did not reach its reservation')
                old = self.row()['fix']
                new_token = ident()
                new_review = control.effect_id(self.report['id'], 'review', '2', S2)
                effect, fresh = self.store.reserve_effect(self.report['id'], new_review, 'review',
                    {'D': D, 'S': S2, 'round': 2}, states={'ready'}, guards={'token': old['token']},
                    state='reviewing', patch={'S': S2, 'D': D, 'round': 2, 'token': new_token,
                                             'phase': 'review_reserved', 'review_effect': new_review})
                self.assertTrue(fresh)
                self.assertIsNotNone(effect)
                self.store.finish_effect(new_review, 'go', {'findings': ''}, states={'reviewing'},
                    guards={'token': new_token}, state='ready', patch={'phase': 'ready'})
            finally:
                release.set(); thread.join(WAIT)
            self.assertFalse(thread.is_alive(), 'Merge request did not finish')
        self.assertEqual(accepted, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], control.FixError)
        self.assertEqual(self.row()['state'], 'ready')
        self.assertEqual(self.row()['fix']['S'], S2)
        self.assertEqual(self.row()['fix']['review_effect'], new_review)
        self.assertIsNone(self.store.outcome(merge_op))
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.git.push_calls, [])

    def test_stop_record_after_go_is_checked_before_accepting_merge(self):
        self.ready()
        self.agents.snapshot['stopped'] = True
        merge_op = ident()
        with self.assertRaises(control.FixError):
            self.service.merge(self.report['id'], S, merge_op)
        self.assertEqual(self.row()['state'], 'stopped')
        self.assertEqual(self.row()['fix']['reason'], control.REASONS['stop'])
        self.assertIsNone(self.store.outcome(merge_op))
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.git.push_calls, [])
        self.assertEqual(self.row()['state'], 'stopped')

    def test_stop_record_after_merge_reservation_still_prevents_push(self):
        self.ready()
        self.service.merge(self.report['id'], S, ident())
        self.agents.snapshot['stopped'] = True
        row = self.pump(lambda row: row['state'] == 'stopped')
        self.assertEqual(row['fix']['reason'], control.REASONS['stop'])
        self.assertEqual(self.git.push_calls, [])

    def test_push_rechecks_that_the_commit_still_equals_owner_consent(self):
        self.ready()
        self.service.merge(self.report['id'], S, ident())
        self.store.amend(self.report['id'], states={'merging'}, patch={'S': S2})
        row = self.pump(lambda row: row['state'] == 'stopped')
        self.assertEqual(row['fix']['reason'], control.REASONS['changed'])
        self.assertEqual(self.git.push_calls, [])

    def test_a_ready_row_without_its_bound_go_cannot_publish(self):
        self.start_fix()
        self.store.amend(self.report['id'], state='ready', patch={'phase': 'ready', 'S': S, 'D': D})
        with self.assertRaises(control.FixError): self.service.merge(self.report['id'], S, ident())
        self.assertEqual(self.git.push_calls, [])

    def test_two_nogos_stop_and_a_changed_commit_after_go_consumes_a_round(self):
        self.agents.verdicts = ['NO-GO', 'NO-GO']
        self.start_fix(); self.agents.message(reply='MOTET_FIX_READY ' + S)
        self.pump(lambda row: row['state'] == 'fixing' and row['fix'].get('phase') == 'waiting'
                  and row['fix'].get('round') == 1)
        self.git.tip = S2; self.agents.message(reply='MOTET_FIX_READY ' + S2)
        row = self.pump(lambda row: row['state'] == 'stopped')
        self.assertEqual(row['fix']['reason'], control.REASONS['reviews'])
        self.assertEqual(len(self.agents.review_calls), 2)
        self.assertEqual(self.git.push_calls, [])

    def test_new_commit_after_go_is_reviewed_again_and_cannot_use_old_consent(self):
        self.ready(); self.git.tip = S2
        self.agents.message(reply='MOTET_FIX_READY ' + S2)
        row = self.pump(lambda row: row['state'] == 'ready' and row['fix'].get('S') == S2)
        self.assertEqual(row['fix']['round'], 2)
        self.assertEqual(len(self.agents.review_calls), 2)
        with self.assertRaises(control.FixError): self.service.merge(self.report['id'], S, ident())
        self.git.tip = S3; self.agents.message(reply='MOTET_FIX_READY ' + S3)
        self.pump(lambda row: row['state'] == 'stopped')
        self.assertEqual(len(self.agents.review_calls), 2)

    def test_recovered_message_reservation_refreshes_before_holding_and_never_resends_absence(self):
        message_id = self.pending_message()
        self.service.close(); self.service = self.new_service(); self.trace.clear()
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.row()['state'], 'message_unknown')
        self.assertEqual(self.agents.enqueue_calls, [])
        self.assertEqual(self.trace[0], ('status', self.agents.run_id))
        self.assertEqual(self.store.effect(message_id)['status'], 'unknown')

    def test_recovery_counts_accepted_message_as_sent_and_does_not_resend(self):
        for state in ('queued', 'dispatching', 'delivered', 'completed'):
            with self.subTest(state=state):
                row = self.row()
                if row['state'] == 'open': self.start_fix()
                message_id = ident(); token = self.row()['fix']['token']
                self.store.reserve_effect(self.report['id'], message_id, 'message',
                    {'run_id': self.agents.run_id, 'text': 'A fictional message.', 'D': D},
                    states={'fixing'}, guards={'token': token},
                    patch={'pending_message': message_id, 'phase': 'message_reserved'})
                self.agents.message(state=state, message_id=message_id)
                self.service.tick(); self.join_tasks()
                self.assertEqual(self.store.effect(message_id)['status'], 'sent')
                self.assertEqual(self.row()['state'], 'fixing')
                self.assertEqual(self.agents.enqueue_calls, [])

    def test_failed_message_is_held_and_only_fresh_never_dispatched_proof_permits_retry(self):
        message_id = self.pending_message(message={'state': 'failed', 'accepted': False})
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.row()['state'], 'message_unknown')
        self.assertEqual(self.agents.enqueue_calls, [])
        self.service.close(); self.service = self.new_service(); self.service.tick(); self.join_tasks()
        self.assertEqual(self.agents.enqueue_calls, [])
        self.agents.snapshot['messages'][0]['never_dispatched'] = True
        self.trace.clear(); self.service.tick(); self.join_tasks()
        self.assertEqual(len(self.agents.enqueue_calls), 1)
        kinds = [x[0] for x in self.trace]
        self.assertLess(kinds.index('status'), kinds.index('enqueue'))
        # The runner's newer accepted record supersedes its old failed proof.
        self.agents.snapshot['messages'] = [m for m in self.agents.snapshot['messages'] if m['state'] == 'queued']
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.store.effect(message_id)['status'], 'sent')
        self.assertEqual(len(self.agents.enqueue_calls), 1)

    def test_unknown_push_deadlines_cannot_restore_ready_and_positive_evidence_merges(self):
        self.ready(); self.git.push_result = 'unknown'
        self.service.merge(self.report['id'], S, ident())
        self.pump(lambda row: row['state'] == 'merge_unknown')
        for answer in (None, False, None):
            self.git.landed_result = answer; self.clock[0] += 10000
            self.service.tick(); self.join_tasks()
            self.assertEqual(self.row()['state'], 'merge_unknown')
            with self.assertRaises(control.FixError): self.service.merge(self.report['id'], S, ident())
        self.git.landed_result = True; self.clock[0] += 10000
        self.pump(lambda row: row['state'] == 'merged')
        self.assertEqual(len(self.git.push_calls), 1)

    def test_crash_with_push_reserved_settles_on_evidence_without_repeating_push(self):
        self.ready(); self.service.merge(self.report['id'], S, ident())
        self.store.amend(self.report['id'], states={'merging'}, patch={'phase': 'push_reserved'})
        self.service.close(); self.service = self.new_service()
        self.pump(lambda row: row['state'] == 'merge_unknown')
        self.assertEqual(self.git.push_calls, [])
        self.git.landed_result = True; self.clock[0] += 1000
        self.pump(lambda row: row['state'] == 'merged')
        self.assertEqual(self.git.push_calls, [])

    def test_changed_origin_stops_without_push_and_stale_base_is_handed_back(self):
        self.ready(); self.git.binding = {'U': 'another-fictional-local-origin', 'helpers': []}
        self.service.merge(self.report['id'], S, ident())
        row = self.pump(lambda row: row['state'] == 'stopped')
        self.assertEqual(row['fix']['reason'], control.REASONS['changed'])
        self.assertEqual(self.git.push_calls, [])

    def test_stop_during_review_cancels_run_and_late_go_cannot_revive_report(self):
        self.start_fix(); self.agents.block_review = True
        self.agents.message(reply='MOTET_FIX_READY ' + S)
        self.service.tick()
        self.assertTrue(self.agents.review_entered.wait(WAIT), 'Review never reached its gate')
        self.agents.snapshot['stopped'] = True
        self.service.tick(); self.join_tasks()
        self.assertTrue(self.agents.review_cancelled.is_set())
        self.assertEqual(self.row()['state'], 'stopped')
        self.assertEqual(self.row()['fix']['reason'], control.REASONS['stop'])
        self.assertEqual(self.git.push_calls, [])

    def test_dismiss_during_review_cancels_run_and_late_go_cannot_revive_report(self):
        self.start_fix(); self.agents.block_review = True
        self.agents.message(reply='MOTET_FIX_READY ' + S); self.service.tick()
        self.assertTrue(self.agents.review_entered.wait(WAIT))
        self.service.dismiss(self.report['id'], ident()); self.join_tasks()
        self.assertTrue(self.agents.review_cancelled.is_set())
        self.assertEqual(self.row()['state'], 'dismissed')
        self.assertEqual(self.service.status()['reports'], [])
        self.assertEqual(self.git.push_calls, [])

    def test_late_open_after_dismiss_is_stopped_and_never_becomes_fixing(self):
        self.agents.open_release = threading.Event()
        self.addCleanup(self.agents.open_release.set)
        self.service.fix(self.report['id'], ident()); self.service.tick()
        self.assertTrue(self.agents.open_entered.wait(WAIT), 'Open never reached its gate')
        self.service.dismiss(self.report['id'], ident())
        self.agents.open_release.set(); self.join_tasks()
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.row()['state'], 'dismissed')
        self.assertEqual(len(self.agents.open_calls), 1)
        self.assertTrue(self.agents.stop_calls)
        self.assertFalse(self.agents.snapshot['occupied'])
        self.assertEqual(self.agents.review_calls, [])

    def test_merged_chat_cleanup_keeps_merged_and_folder_delete_waits_for_dismiss_and_confirmed_stop(self):
        self.ready(); self.service.merge(self.report['id'], S, ident())
        self.pump(lambda row: row['state'] == 'merged')
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.row()['state'], 'merged')
        self.assertTrue(self.agents.stop_calls)
        self.assertEqual(self.git.deleted, [])
        self.agents.stop_confirmed = False; self.agents.snapshot['occupied'] = True
        self.service.dismiss(self.report['id'], ident()); self.service.tick(); self.join_tasks()
        self.assertEqual(self.git.deleted, [])
        self.agents.stop_confirmed = True
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.git.deleted, [self.agents.folder])
        self.assertEqual(self.row()['state'], 'dismissed')

    def test_unavailable_stop_status_holds_completed_review_result_without_spending_another_round(self):
        self.start_fix()
        original = self.agents.review
        def review(*args, **kwargs):
            result = original(*args, **kwargs)
            self.agents.status_error = True
            return result
        self.agents.review = review
        self.agents.message(reply='MOTET_FIX_READY ' + S)
        self.service.tick(); self.join_tasks()
        self.assertEqual(self.row()['state'], 'reviewing')
        self.assertEqual(self.row()['fix']['phase'], 'review_result')
        self.assertEqual(len(self.agents.review_calls), 1)
        self.agents.status_error = False
        self.pump(lambda row: row['state'] == 'ready')
        self.assertEqual(len(self.agents.review_calls), 1)
        self.assertEqual(self.row()['fix']['round'], 1)


class RealGitLoopTests(ControlFixture):
    """One complete local repository path; all provider behavior remains fake."""
    def test_real_local_bare_loop_publishes_only_after_exact_owner_merge(self):
        import test_motet_fix_git as git_fixtures
        case = git_fixtures.GitBackendTests(methodName='runTest'); case.setUp(); self.addCleanup(case.doCleanups)
        self.service.close()
        self.git = case.backend; self.config = FakeConfig(case.owner); self.service = self.new_service()
        self.report = self.add_report()
        delivered = []
        def build(prepared, text):
            commit = case.commit(Path(self.agents.folder), 'fixed.txt', 'A fictional repair.\n', 'Repair an example')
            delivered.append(commit)
            self.agents.message(reply='MOTET_FIX_READY ' + commit)
        self.agents.on_open = build
        self.start_fix(); self.pump(lambda row: row['state'] == 'ready')
        before = case.git('rev-parse', 'refs/heads/dev', cwd=case.origin).strip()
        self.assertEqual(before, case.base)
        self.assertEqual(self.row()['fix']['S'], delivered[0])
        self.service.merge(self.report['id'], delivered[0], ident())
        self.pump(lambda row: row['state'] == 'merged')
        after = case.git('rev-parse', 'refs/heads/dev', cwd=case.origin).strip()
        self.assertEqual(after, delivered[0])
        folder = Path(self.agents.folder)
        self.assertTrue(folder.exists())
        self.service.dismiss(self.report['id'], ident()); self.service.tick(); self.join_tasks()
        self.assertFalse(folder.exists())


if __name__ == '__main__':
    unittest.main()
