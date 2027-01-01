"""Checked storage, the signed service status and the two status commands."""
import ast
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from email.message import Message
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from duplum import storage
from duplum.__main__ import main
from duplum.service_config import COMMAND_DISABLED, Release
from duplum.service_health import ServiceHealth, WorkerSample
from duplum.service_owner import Credential, OwnerChannel, OwnerClient, OwnerIncompatible, OwnerUnavailable, owner_credential
from duplum.service_runtime import PreparedServe, RunningStatus, ServiceStop, StopLocks, open_owner
from duplum.services import LiveStatus, Service


PORT = 9417
HELD = ('A Duplum that is not answering already holds the records, so this one did not start. '
        'Logging out and in again restarts it.')
FIXTURES = Path(__file__).resolve().parent
FixtureManager = runpy.run_path(str(FIXTURES / 'test_services.py'))['FixtureManager']

# Motet's dormant stage route (D1.2) and the bridge's dormant stage client reuse the owner credential and
# signatures; only the explicit prepare_server(stage_route=True) imports the route, and nothing in daily use the client.
_PREPARED_MODULES = {'service_health', 'service_listener', 'service_owner', 'service_runtime', 'motet_stage', 'host_stage'}


def prepared_references(source):
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ''] + [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
              and getattr(node.func, 'id', getattr(node.func, 'attr', None)) in ('__import__', 'import_module')
              and isinstance(node.args[0].value, str)):
            names = [node.args[0].value]
        else:
            continue
        found.update(name.rsplit('.', 1)[-1] for name in names)
    return found & _PREPARED_MODULES


def request_connection(channel, on_send=None, flush=None, after_handle=None):
    @contextmanager
    def connect():
        handler = SimpleNamespace(command='POST', server=SimpleNamespace(server_address=('127.0.0.1', PORT)),
                                  connection=Mock(), wfile=SimpleNamespace(flush=flush or (lambda: None)))

        def request(path, raw, headers):
            answer = []

            def send(code, body, extra=()):
                response_headers = Message()
                for name, value in extra:
                    response_headers[name] = value
                if on_send is not None:
                    on_send(path, code, body)
                answer.append((code, body, response_headers))

            handler.path, handler.rfile, handler.send = path, BytesIO(raw), send
            handler.headers = Message()
            for name, value in dict(headers, Host=f'127.0.0.1:{PORT}', **{'Content-Length': str(len(raw))}).items():
                handler.headers[name] = value
            channel.handle(handler)
            if after_handle is not None:
                after_handle(handler)
            result, = answer
            return result

        yield request

    return connect


class ServiceRuntimeTests(unittest.TestCase):
    def test_daily_code_cannot_import_the_prepared_service(self):
        root = FIXTURES.parents[1]
        callers = {}
        for folder in ('duplum/src', 'src', 'scripts'):
            for candidate in (root / folder).rglob('*.py'):
                references = prepared_references(candidate.read_text(encoding='utf-8'))
                if references:
                    callers[candidate.relative_to(root).as_posix()] = references
        listed = {'duplum/src/duplum/service_runtime.py': {'service_owner'},
                  'src/motet_stage.py': {'service_owner'}, 'src/server.py': {'motet_stage'},
                  'duplum/src/duplum/host_stage.py': {'service_owner'}}
        self.assertEqual(callers, listed)
        # Each importer is listed by name: one more, of any of these modules, is refused.
        for source, module in (('import motet_stage', 'motet_stage'), ('from duplum import host_stage', 'host_stage'),
                               ('from duplum.service_owner import owner_credential', 'service_owner')):
            with self.subTest(unlisted=source):
                found = prepared_references(source)
                self.assertEqual(found, {module})       # detected, so the scan above would list this importer
                self.assertNotEqual(dict(callers, **{'src/fictional_reader.py': found}), listed)
        for source, module in (
                ('import motet_stage', 'motet_stage'),
                ('import duplum.host_stage as stage', 'host_stage'),
                ('import duplum.service_health as service', 'service_health'),
                ('from duplum import service_listener', 'service_listener'),
                ('from .service_owner import OwnerClient', 'service_owner'),
                ('importlib.import_module("duplum.service_runtime")', 'service_runtime')):
            with self.subTest(source=source):
                self.assertEqual(prepared_references(source), {module})

    def storage_fixture(self, state='split'):
        fixture_type = runpy.run_path(str(FIXTURES / 'test_storage.py'))['StorageTests']
        fixture = fixture_type()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.pair(state)
        return fixture

    def test_shipped_serve_is_dormant_even_with_options(self):
        production = Mock(fixture=False)
        with redirect_stderr(StringIO()) as error:
            self.assertEqual(main(['serve', '--state-dir', 'fictional', '--port', str(PORT)],
                                  production=production), 1)
        self.assertEqual(error.getvalue(), COMMAND_DISABLED + '\n')
        production.run.assert_not_called()
        with redirect_stdout(StringIO()) as output, self.assertRaises(SystemExit) as done:
            main(['--help'])
        self.assertEqual(done.exception.code, 0)
        self.assertNotIn('serve', output.getvalue())
        production.fixture = True
        production.run.return_value = 0, ('Duplum has stopped.',)
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(['serve', '--state-dir', 'fictional', '--port', str(PORT)],
                                  production=production), 0)
        production.run.assert_called_once_with('fictional', PORT)
        self.assertEqual(output.getvalue(), 'Duplum has stopped.\n')

    def test_signed_status_uses_open_snapshot_under_the_lifetime_lock(self):
        fixture = self.storage_fixture()
        args = ['storage', 'status', '--state-dir', str(fixture.host)]
        unused_online = Mock()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(args, online=unused_online), 0)
        self.assertTrue(json.loads(output.getvalue())['origin_match'])
        unused_online.records.assert_not_called()

        with storage.open_checked(str(fixture.partner)) as opened:
            health = ServiceHealth(lambda: WorkerSample(True, False, 15), Mock(), clock=lambda: 10)
            channel = open_owner(opened, PORT, '2.3.4', health)
            credential = owner_credential(opened.folder)
            client = OwnerClient(credential, PORT, fixture.origin, request_connection(channel),
                                 format_version=storage.FORMAT_VERSION, reader=storage.CURRENT_READER)
            self.assertFalse(client.status()['ready'])
            self.assertTrue(health.startup_complete()['ready'])
            status = RunningStatus(client, lambda: True)
            release = Release(fixture.root, '1.2.3', ('fixture program',))
            service = Service(fixture.root, FixtureManager(fixture.root), {}, lambda: release,
                              status, PORT, fixture=True)
            opened.status_at_open()['records']['state'] = 'edited copy'
            with patch.object(storage, '_connect', side_effect=AssertionError('second opener')), \
                    patch.object(storage, '_read_meta', side_effect=AssertionError('second marker read')):
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(main(args, online=status), 0)
                self.assertEqual(json.loads(output.getvalue()), {
                    'state': 'split', 'origin': fixture.origin, 'origin_match': None,
                    'reader': storage.CURRENT_READER, 'host_reader': None, 'duplum_reader': storage.CURRENT_READER,
                })
                self.assertEqual(service.run('status'), (0, (
                    'Duplum is running, but is not set up to start when you log in.', 'Version: 2.3.4')))
        with self.assertRaises(storage.StorageError):
            opened.status_at_open()

    def test_only_the_signed_status_carries_a_lasting_not_answering_and_status_prints_h61(self):
        fixture = self.storage_fixture()
        release = Release(fixture.root, '2.3.4', ('fixture program',))
        asked = []
        with storage.open_checked(str(fixture.partner)) as opened:
            for host_state, expected in ((None, None), (lambda: asked.append(1) or False, None),
                                         (lambda: asked.append(1) or True, 'not_answering')):
                with self.subTest(expected=expected, given=host_state is not None):
                    health = ServiceHealth(lambda: WorkerSample(True, False, 15), Mock(), clock=lambda: 10)
                    health.startup_complete()
                    before = len(asked)
                    channel = open_owner(opened, PORT, '2.3.4', health, host_state=host_state)
                    health.snapshot()                   # the shared health never asks the host
                    self.assertNotIn('host', health.snapshot())
                    self.assertEqual(len(asked), before)
                    client = OwnerClient(owner_credential(opened.folder), PORT, fixture.origin,
                                         request_connection(channel), format_version=storage.FORMAT_VERSION,
                                         reader=storage.CURRENT_READER)
                    self.assertEqual(client.status()['host'], expected)
                    status = RunningStatus(client, lambda: True)
                    self.assertEqual(status.status().host, expected)
                    service = Service(fixture.root, FixtureManager(fixture.root), {}, lambda: release,
                                      status, PORT, fixture=True)
                    lines = ('Duplum is running, but is not set up to start when you log in.', 'Version: 2.3.4')
                    if expected:                        # WORDING.md H61, after the E8 sentence and the version
                        lines += ('Motet is not answering Duplum, so agent messaging is waiting.',)
                    self.assertEqual(service.run('status'), (0, lines))
        stopped = Service(fixture.root, FixtureManager(fixture.root), {}, lambda: release,
                          SimpleNamespace(status=lambda: LiveStatus(False, host='not_answering')), PORT, fixture=True)
        self.assertEqual(len(stopped.run('status')[1]), 2)    # never while Duplum is not running

    def test_no_online_answer_does_not_claim_the_host_lock_belongs_to_duplum(self):
        client = Mock()
        client.status.side_effect = OwnerUnavailable()
        args = ['storage', 'status', '--state-dir', 'fictional']
        for held, sentence in ((True, HELD), (False, 'Duplum storage status could not verify '
                                              'the private records. Nothing was changed.')):
            with self.subTest(held=held), patch.object(storage, 'status', side_effect=BlockingIOError()), \
                    redirect_stderr(StringIO()) as error, redirect_stdout(StringIO()) as output:
                self.assertEqual(main(args, online=RunningStatus(client, lambda: held)), 1)
            self.assertEqual(error.getvalue(), sentence + '\n')
            self.assertEqual(output.getvalue(), '')

    def test_prepared_records_do_not_publish_an_owner_key(self):
        fixture = self.storage_fixture('prepared')
        with storage.open_checked(str(fixture.partner)) as opened:
            with self.assertRaises(ValueError):
                open_owner(opened, PORT, '2.3.4', Mock())
        self.assertFalse((fixture.partner / 'owner-credential.json').exists())

    def test_serve_announces_ready_once_and_closes_before_returning(self):
        calls = []
        health = ServiceHealth(lambda: WorkerSample(True, False, 20), Mock(), clock=lambda: 10)

        def wait(notify):
            notify()
            self.assertEqual(calls, ['open'])
            health.startup_complete()
            notify()
            notify()
            return 0

        @contextmanager
        def prepare(state_dir, port):
            self.assertEqual((state_dir, port), ('fictional', PORT))
            calls.append('open')
            try:
                yield SimpleNamespace(health=health, wait=wait)
            finally:
                calls.append('close')

        serve = PreparedServe(prepare, Mock(), calls.append, fixture=True)
        self.assertEqual(serve.run('fictional', PORT), (0, ('Duplum has stopped.',)))
        self.assertEqual(calls, ['open', 'Duplum is running. Press Ctrl-C to stop it.', 'close'])

    def test_serve_leaves_existing_holder_alone_and_prints_fixed_fault(self):
        holder, emit = Mock(), Mock()
        prepare = Mock(side_effect=BlockingIOError())
        serve = PreparedServe(prepare, holder, emit, fixture=True)
        for live, result in (
                (LiveStatus(True, True), (0, ('Duplum is already running.',))),
                (LiveStatus(True, False), (1, ('Duplum is running but not ready yet.',))),
                (LiveStatus(False), (1, (HELD,)))):
            with self.subTest(live=live):
                holder.status.return_value = live
                self.assertEqual(serve.run('fictional', PORT), result)
        prepare.side_effect = RuntimeError('private fixture detail')
        self.assertEqual(serve.run('fictional', PORT), (1, (
            'Duplum stopped because of a fault. Start it again with: duplum serve',)))
        emit.assert_not_called()

    def test_stop_ack_precedes_ordered_teardown_and_retry_is_idempotent(self):
        fixture = self.storage_fixture()
        lifecycle = ServiceStop()
        steps = ('close_admission', 'settle', 'join_handlers', 'join_worker', 'close_records', 'release_lock')
        seen = []
        teardown = {step: (lambda name=step: seen.append(name)) for step in steps}
        health = ServiceHealth(lambda: None, Mock())  # Admission is already closed during startup.
        with storage.open_checked(str(fixture.partner)) as opened:
            channel = open_owner(opened, PORT, '2.3.4', health, stop=lifecycle)

            def send(path, code, raw):
                if path.endswith('/rpc'):
                    self.assertEqual((code, json.loads(raw)), (200, {'result': {'accepted': True}}))
                    self.assertTrue(lifecycle.requested.is_set())
                    if not seen:
                        self.assertFalse(lifecycle.finish(**teardown))

            def flush():
                if not seen:
                    self.assertFalse(lifecycle.acknowledged.is_set())
                seen.append('flush_ack')

            credential = owner_credential(opened.folder)
            client = OwnerClient(credential, PORT, fixture.origin, request_connection(channel, send, flush),
                                 format_version=storage.FORMAT_VERSION, reader=storage.CURRENT_READER)
            self.assertFalse(lifecycle.finish(**teardown))
            self.assertTrue(client.request_stop())
            self.assertEqual(client.status()['state'], 'stopping')
            self.assertTrue(client.request_stop())
            self.assertEqual(seen, ['flush_ack', 'flush_ack'])
            self.assertTrue(lifecycle.finish(**teardown))
            self.assertTrue(lifecycle.finish(**teardown))
            self.assertEqual(seen[2:], list(steps))

    def test_owner_command_stops_an_answering_signed_service_before_it_checks_the_locks(self):
        fixture = self.storage_fixture()
        manager = FixtureManager(fixture.partner)
        lifecycle = ServiceStop()
        trace = []
        health = ServiceHealth(lambda: None, Mock())
        with storage.open_checked(str(fixture.partner)) as opened:
            channel = open_owner(opened, PORT, '2.3.4', health, stop=lifecycle)

            def flush():
                trace.append('acknowledged')

            def exit_service():
                return lifecycle.finish(
                    close_admission=lambda: trace.append('closed admission'),
                    settle=lambda: trace.append('settled'),
                    join_handlers=lambda: trace.append('joined handlers'),
                    join_worker=lambda: trace.append('joined worker'),
                    close_records=lambda: trace.append('closed records'),
                    release_lock=lambda: trace.append('released lock'),
                )

            def check():
                trace.append('checked lock')
                return 'released lock' in trace

            def bridge_locked():
                trace.append('checked bridge lock')
                return 'released lock' not in trace

            credential = owner_credential(opened.folder)
            client = OwnerClient(credential, PORT, fixture.origin, request_connection(channel, flush=flush),
                                 format_version=storage.FORMAT_VERSION, reader=storage.CURRENT_READER)
            probe = RunningStatus(client, bridge_locked, exit_service, stop_locks=StopLocks(*([check] * 6)))
            service = Service(fixture.partner, manager, {}, Mock(), probe, PORT, fixture=True)
            self.assertEqual(service.run('stop'), (0, (
                'Duplum has been stopped. It starts again when you next log in, or with:', 'duplum service start')))
        self.assertEqual(trace, [
            'acknowledged', 'closed admission', 'settled', 'joined handlers', 'joined worker', 'closed records',
            'released lock', *(['checked lock'] * 6), 'checked bridge lock',
        ])
        self.assertEqual(manager.calls, [])

    def test_stop_needs_authority_identity_and_empty_arguments(self):
        fixture = self.storage_fixture()
        lifecycle = ServiceStop()
        replies = []
        with storage.open_checked(str(fixture.partner)) as opened:
            channel = open_owner(opened, PORT, '2.3.4', ServiceHealth(lambda: None, Mock()), stop=lifecycle)
            credential = owner_credential(opened.folder)
            exchange = request_connection(channel, lambda path, code, body: replies.append((code, json.loads(body))))
            options = dict(format_version=storage.FORMAT_VERSION, reader=storage.CURRENT_READER)
            wrong_key = Credential(credential.ident, '0' * 64)
            with self.assertRaises(OwnerUnavailable):
                OwnerClient(wrong_key, PORT, fixture.origin, exchange, **options).request_stop()
            with self.assertRaises(OwnerIncompatible):
                OwnerClient(credential, PORT, fixture.origin + 1, exchange, **options).request_stop()
            client = OwnerClient(credential, PORT, fixture.origin, exchange, **options)
            with self.assertRaises(OwnerUnavailable):
                client._request('rpc', {'method': 'service.stop', 'params': {'unexpected': True}})
            self.assertEqual(replies[-1], (400, {'error': 'Duplum did not understand this request. Nothing was changed.'}))
            self.assertFalse(lifecycle.requested.is_set())

    def test_stop_ack_alone_never_confirms_exit_or_unlock(self):
        client, exited, lock_held = Mock(), Mock(return_value=False), Mock(return_value=True)
        status = RunningStatus(client, lock_held, exited)
        client.request_stop.side_effect = OwnerUnavailable()
        self.assertFalse(status.stop())
        exited.assert_not_called()
        client.request_stop.side_effect = None
        client.request_stop.return_value = True
        self.assertFalse(status.stop())
        lock_held.return_value = False
        self.assertFalse(status.stop())
        lock_held.return_value = True
        exited.return_value = True
        self.assertFalse(status.stop())
        lock_held.return_value = False
        self.assertTrue(status.stop())

    def test_failed_stop_reply_still_allows_teardown_after_one_attempt(self):
        for failure in ('send', 'flush'):
            with self.subTest(failure=failure):
                lifecycle = ServiceStop()
                credential = Credential('f6747cfa-5847-4a99-902f-18072d977354', '1' * 64)
                channel = OwnerChannel(credential, PORT, 4711, Mock(), lambda: False, stop=lifecycle)
                attempted = []
                names = ('close_admission', 'settle', 'join_handlers', 'join_worker', 'close_records', 'release_lock')
                teardown = {name: Mock() for name in names}

                def fail_at(phase):
                    attempted.append(phase)
                    self.assertTrue(lifecycle.requested.is_set())
                    self.assertFalse(lifecycle.finish(**teardown))
                    if phase == failure:
                        raise BrokenPipeError()

                wire = request_connection(channel, lambda path, *_: fail_at('send') if path.endswith('/rpc') else None,
                                          lambda: fail_at('flush'))
                client = OwnerClient(credential, PORT, 4711, wire, format_version=1, reader=1)
                with self.assertRaises(OwnerUnavailable):
                    client.request_stop()
                self.assertEqual(attempted, ['send'] if failure == 'send' else ['send', 'flush'])
                self.assertTrue(lifecycle.finish(**teardown))
                for step in teardown.values():
                    step.assert_called_once_with()
