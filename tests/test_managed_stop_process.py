#!/usr/bin/env python3
"""The owner's stop of a chat Motet started, with real processes on a Mac.

The fictional Claude is the one the Windows end-to-end test runs (test_managed_windows_end_to_end.FICTIONAL_CLAUDE),
run here as a script with this Python, with three marker files in its folder: one makes it also start a background
process in a session of its own (as a program that detaches does), one makes it ignore SIGTERM, and one makes it
outlive the end of its input (so it outlives its supervisor). Its grandchild stays in its process group. A real
supervisor (claude_managed_runner.serve) runs it, with one change: the pin it checks Claude against is the fictional
build's; one test gives it an older Motet's commands. The manager talks to the supervisor over its real socket, and
the stop goes through the real route.

Checked: Stop through the route ends Claude and its group, and the supervisor then ends; a Claude that ignores
SIGTERM is ended by SIGKILL; a process in a session of its own is never signalled and keeps the stop unconfirmed until
it is gone; without its supervisor nothing is signalled and the end is never confirmed (the whole tree cannot be seen);
a bystander whose command line names the run is never adopted as its supervisor; a recorded process ID that now names
another process is never signalled; an older supervisor's shutdown leaves the stop unconfirmed while its tree runs,
and for good once its group was not seen ending (the identities first seen having gone are no evidence).
Only the group signal is ever sent. No real Claude is started; fictional names only.

No fixture outlives its test. The supervisors are detached, as the real one is, so nothing about the test process's
end reaches them. Instead every process a test starts (supervisor, Claude, what Claude starts, bystanders) waits on
the test's lifeline: a file the test process holds locked. The lock is released at the test's cleanup or when the test
process ends in any way, killed or interrupted before its cleanups, and each of them then ends (Claude with its
group). The class checks, when it finishes, that no process it started is still running; runs stopped in the middle
of a test and at the end of each test, before its cleanups, are checked to leave none. (A run killed before its
cleanups can still leave its folder, with no process in it.)

Run: python3 tests/test_managed_stop_process.py
"""
import contextlib
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / 'src'
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(HERE))
import claude_managed
import claude_managed_runner as runner
import managed_process_tree as tree
from new_chat_types import FrozenFolder
import server
from test_managed_windows_end_to_end import FICTIONAL_CLAUDE

MAC = sys.platform == 'darwin'

# A process that waits on a lifeline: it ends when the lock is released, or after its own time (SIGALRM).
SLEEPER = ("import fcntl, os, signal, sys; signal.alarm(%d); "
           "fcntl.flock(os.open(sys.argv[1], os.O_RDONLY), fcntl.LOCK_SH)")


def sleeper(lifeline, seconds):
    return [sys.executable, '-c', SLEEPER % seconds, str(lifeline)]


class Lifeline:
    """A file this process holds locked, for as long as the test runs: released at its cleanup, or by the system
    when this process ends however it ends. The processes the test starts wait on it (``sleeper``)."""
    def __init__(self, path):
        import fcntl
        self.path = Path(path)
        self.fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

# The Windows end-to-end test's fictional Claude, with the two additions this test needs.
GRANDCHILD = ("    grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
              "stdin=subprocess.DEVNULL,\n                                  stdout=subprocess.DEVNULL, "
              "stderr=subprocess.DEVNULL)\n")
RECORD = "'grandchild': grandchild.pid,"
MAIN = "def main():\n"
CLAUDE_LIFELINE = (
    "def main():\n"
    "    if os.path.exists('fictional-lifeline'):          # the test's: at its end, Claude and its group end\n"
    "        import fcntl, signal, threading\n"
    "        def lifeline():\n"
    "            fcntl.flock(os.open('fictional-lifeline', os.O_RDONLY), fcntl.LOCK_SH)\n"
    "            os.killpg(0, signal.SIGKILL)\n"
    "        threading.Thread(target=lifeline, daemon=True).start()\n")
SLEEP_120 = "[sys.executable, '-c', 'import time; time.sleep(120)']"
LOOP_END = "                  'result': 'Fictional reply after ' + behavior + '.'})\n"


def fictional_claude():
    source = FICTIONAL_CLAUDE
    for old in (GRANDCHILD, RECORD, LOOP_END, MAIN):
        assert source.count(old) == 1, old
    source = source.replace(MAIN, CLAUDE_LIFELINE)
    source = source.replace('#!python', '#!' + os.path.realpath(sys.executable), 1)
    source = source.replace(GRANDCHILD, GRANDCHILD + (
        "    detached = (subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
        "stdin=subprocess.DEVNULL,\n                                stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL, start_new_session=True) if os.path.exists('fictional-detach') else None)\n"
        "    if os.path.exists('fictional-ignore-term'):\n"
        "        import signal\n"
        "        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"))
    source = source.replace(RECORD, RECORD + " 'detached': detached.pid if detached else None,")
    source = source.replace(LOOP_END, LOOP_END + (
        "    if os.path.exists('fictional-linger'):\n"
        "        import time\n"
        "        time.sleep(120)\n"))
    assert source.count(SLEEP_120) == 2
    return source.replace(SLEEP_120, repr(sleeper('fictional-lifeline', 120)).replace(
        repr(sys.executable), 'sys.executable'))


SUPERVISOR = r'''import fcntl, os, sys, threading
sys.path.insert(0, %r)
import claude_managed_runner as runner
runner.PINNED_SHA256 = sys.argv[2]
def lifeline(path):                          # the test's: at its end the supervisor ends (its Claude ends itself)
    fcntl.flock(os.open(path, os.O_RDONLY), fcntl.LOCK_SH)
    os._exit(3)
threading.Thread(target=lifeline, args=(os.environ.pop('FICTIONAL_LIFELINE'),), daemon=True).start()
if sys.argv[3:] == ['legacy']:
    # A supervisor as an older Motet started it: it knows no 'stop', only 'shutdown' (SIGTERM to Claude alone).
    command = runner.Runner.command
    def older(self, name, params):
        if name == 'stop':
            runner._fail('invalid_request')
        return command(self, name, params)
    runner.Runner.command = older
raise SystemExit(runner.serve(sys.argv[1]))
'''


def alive(pid):
    """Running (not ended, and not a zombie waiting to be reaped)."""
    row = tree.table().get(pid)
    return tree.alive(row)


def running(identity, rows=None):
    """The process with this ID and start time is still running (an ID taken by a later process is not it)."""
    pid, start = identity
    row = (tree.table() if rows is None else rows).get(pid)
    return tree.alive(row) and row.start == start


def identities(pids):
    rows = tree.table()
    return [(pid, rows[pid].start) for pid in pids if pid in rows]


def end_left(started, seconds=10):
    """Wait, bounded, for these processes to end; SIGKILL any still running (by ID and start time); return those."""
    deadline = time.monotonic() + seconds
    while True:
        rows = tree.table()
        left = [identity for identity in started if running(identity, rows)]
        if not left or time.monotonic() > deadline:
            break
        time.sleep(.05)
    for pid, _ in left:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    return left


def gone(pid, seconds=10):
    deadline = time.monotonic() + seconds
    while alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(.05)
    return True


@unittest.skipUnless(MAC, 'a real supervisor and the fictional Claude: macOS, where managed Claude runs on POSIX')
class MacStopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.everything = []          # the ID and start time of every process the class's tests started

    @classmethod
    def tearDownClass(cls):
        left = end_left(cls.everything)
        if left:
            raise AssertionError('processes the tests started outlived them (now ended): %r' % left)

    def setUp(self):
        # Short: the supervisor's socket path must stay under the Mac's 104 bytes.
        base = Path(tempfile.mkdtemp(prefix='ms', dir='/tmp')).resolve()
        self.addCleanup(shutil.rmtree, str(base), True)      # registered first, so it runs after every process ends
        base.chmod(0o700)
        self.started = {}
        self.supervisors = []
        self.legacy = []
        self.bystanders = []
        self.addCleanup(self.end_everything)
        self.state = base / '.live-room'
        self.state.mkdir(mode=0o700)
        self.project = base / 'orchard'
        self.project.mkdir(mode=0o700)
        self.lifeline = Lifeline(self.project / 'fictional-lifeline')       # before any process starts
        self.exe = base / 'fictional-claude'
        content = fictional_claude().encode('utf-8')
        self.exe.write_bytes(content)
        self.exe.chmod(0o700)
        self.sha = hashlib.sha256(content).hexdigest()
        self.supervisor = base / 'supervisor.py'
        self.supervisor.write_text(SUPERVISOR % str(SRC), encoding='utf-8')
        pinned = mock.patch.object(runner, 'PINNED_SHA256', self.sha)    # the readers in this process
        pinned.start()
        self.addCleanup(pinned.stop)
        st = self.project.stat()
        self.folder = FrozenFolder('orchard', 'revision', 'Orchard', str(self.project), st.st_dev, st.st_ino)

    def end_everything(self):
        try:
            started = self.started or self.recorded()     # a test that failed in its start: what Claude recorded
            self.everything.extend(identities(started.values()))
            for pid in started.values():
                if alive(pid):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)      # the test's own fictional processes, which it started
        finally:
            if hasattr(self, 'lifeline'):
                self.lifeline.release()                    # everything still waiting on it ends
            for process in self.supervisors:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=30)

    def bystander(self, *args):
        """A process of a session of its own that is not part of the run (``args`` follow its lifeline)."""
        process = subprocess.Popen(sleeper(self.lifeline.path, 60) + list(args), stdin=subprocess.DEVNULL,
                                   start_new_session=True)
        self.bystanders.append(process)
        self.everything.extend(identities([process.pid]))
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def recorded(self):
        """The process IDs the fictional Claude recorded at its start, or none if it has not."""
        try:
            with open(str(self.project / 'fictional-claude.json')) as source:
                record = json.load(source)
        except FileNotFoundError:
            return {}
        return {name: record[name] for name in ('claude', 'grandchild', 'detached') if record[name]}

    def end_ourselves(self, *names):
        """The test ends its own fictional processes, as the owner would with the Terminal command."""
        for name in names:
            if alive(self.started[name]):
                os.kill(self.started[name], signal.SIGKILL)
            self.assertTrue(gone(self.started[name]), name)

    def spawn(self, run_dir):
        """The supervisor's start as spawn_runner makes it (its own session, no inherited streams)."""
        process = subprocess.Popen([sys.executable, str(self.supervisor), str(run_dir), self.sha] + self.legacy,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True, close_fds=True,
                                   env=dict(os.environ, FICTIONAL_LIFELINE=str(self.lifeline.path)))
        self.supervisors.append(process)
        self.everything.extend(identities([process.pid]))

    def start(self, *markers):
        for name in markers:
            (self.project / name).write_text('')
        manager = claude_managed.ManagedClaude(
            self.state, home=self.state.parent, enabled=True, configuration_ready=True,
            _test_dependencies=claude_managed.TestDependencies(
                executable=dict(path=str(self.exe), version=claude_managed.VERSION, sha256=self.sha),
                spawn=self.spawn, request=claude_managed.client_request, read_snapshot=runner.read_snapshot,
                directory=None, launch_timeout=claude_managed.STARTUP_TIMEOUT,
                read_message=runner.read_message, read_decision=runner.read_decision,
                real_processes=True))           # the stop's own process work is the real one here
        run_id = manager.reserve(self.folder, str(uuid.uuid4()))
        native = manager.launch_once(run_id, self.folder, lambda *args: None)
        self.started = self.recorded()
        self.assertIn('claude', self.started, 'the fictional Claude recorded its start')
        self.everything.extend(identities(self.started.values()))
        for name, pid in self.started.items():
            self.assertTrue(alive(pid), name)
        claude = tree.table()[self.started['claude']]
        self.assertEqual(claude.pgid, claude.pid, 'Claude leads its own process group')
        if 'detached' in self.started:
            self.assertNotEqual(tree.table()[self.started['detached']].pgid, claude.pgid, 'the detached one left it')
        return manager, run_id, native

    def assert_all_gone(self):
        for name, pid in self.started.items():
            self.assertTrue(gone(pid), '%s (process %d) is still running' % (name, pid))

    @contextmanager
    def route(self, manager):
        httpd = server.Server(('127.0.0.1', 0), server.H)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        with mock.patch.object(server, 'CLAUDE_MANAGED', manager), mock.patch.object(server, 'MESSAGING', None), \
                mock.patch.object(server, 'PORT', httpd.server_port), mock.patch.object(server, 'KEY', 'fictional-owner'):
            thread.start()

            def post(path, body):
                connection = http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=30)
                raw = json.dumps(body)
                connection.request('POST', path, raw, {'X-Live-Room-Key': 'fictional-owner',
                                                       'Content-Type': 'application/json'})
                response = connection.getresponse()
                result = response.status, json.loads(response.read())
                connection.close()
                return result
            try:
                yield post
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join()

    def test_stop_through_the_route_ends_claude_and_everything_it_started(self):
        manager, run_id, native = self.start()
        with self.route(manager) as post:
            status, reply = post('/api/managed-claude/runs/%s/stop' % run_id,
                                 {'requestId': str(uuid.uuid4()), 'agent': 'c:' + native})
        self.assertEqual(status, 200, reply)
        self.assertEqual((reply['state'], reply['ownerStop']['outcome'], reply['already']), ('exited', 'stopped', False))
        self.assert_all_gone()
        self.assertEqual(self.supervisors[-1].wait(timeout=30), 0)        # the supervisor ends after the exit
        with manager._registry() as db:
            self.assertFalse(manager._row(db, run_id)['occupied'])

    def test_a_claude_that_ignores_sigterm_is_ended_with_sigkill(self):
        manager, run_id, native = self.start('fictional-ignore-term')
        began = time.monotonic()
        result = manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)
        self.assertEqual(result['ownerStop']['outcome'], 'stopped')
        self.assertGreaterEqual(time.monotonic() - began, tree.GENTLE_SECONDS - .5, 'SIGTERM was waited for first')
        self.assert_all_gone()
        self.assertEqual(manager.status(run_id)['nativeExit']['code'], -signal.SIGKILL)

    def test_a_process_that_left_claudes_group_is_never_signalled_and_keeps_the_stop_unconfirmed(self):
        manager, run_id, native = self.start('fictional-detach')
        result = manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)
        self.assertEqual((result['state'], result['ownerStop']['outcome']), ('exited', 'unconfirmed'))
        self.assertTrue(gone(self.started['claude']) and gone(self.started['grandchild']), 'its group ended')
        self.assertTrue(alive(self.started['detached']), 'a process in a session of its own is not signalled')
        self.assertEqual(manager.status(run_id)['ownerStop']['outcome'], 'unconfirmed')
        self.end_ourselves('detached')
        self.assertEqual(manager.status(run_id)['ownerStop']['outcome'], 'stopped', 'confirmed once it is gone')

    def test_without_its_supervisor_nothing_is_signalled_and_the_end_is_never_confirmed(self):
        manager, run_id, native = self.start('fictional-linger')
        supervisor = self.supervisors[-1]
        supervisor.kill()
        supervisor.wait(timeout=30)
        time.sleep(.3)
        result = manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)
        self.assertEqual(result['ownerStop']['outcome'], 'unconfirmed')
        for name, pid in self.started.items():
            self.assertTrue(alive(pid), name + ' is not signalled without its supervisor')
        self.end_ourselves('claude', 'grandchild')
        result = manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)           # Try again
        # Claude is seen gone and its slot is released, but without its supervisor nothing showed the whole tree
        # ending (a program that left its group and lost its parent would be invisible): never "stopped".
        self.assertEqual((result['state'], result['ownerStop']['outcome']), ('exited', 'unconfirmed'))
        with manager._registry() as db:
            self.assertFalse(manager._row(db, run_id)['occupied'])

    def test_a_process_whose_command_names_the_run_is_never_adopted_as_its_supervisor(self):
        manager, run_id, native = self.start('fictional-linger')
        supervisor = self.supervisors[-1]
        supervisor.kill()
        supervisor.wait(timeout=30)
        run_dir = manager._run_dir(run_id)
        # A bystander whose command line names the runner and ends with this run's folder, as the supervisor's does.
        runner_path = str(SRC / 'claude_managed_runner.py')
        bystander = self.bystander(runner_path, str(run_dir))
        self.end_ourselves('claude', 'grandchild')                 # the recorded Claude is gone
        import fcntl
        held = os.open(str(run_dir / 'run.lock'), os.O_RDONLY)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)             # a supervisor lock still held, as if hung
        try:
            self.assertEqual(manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)['ownerStop']['outcome'],
                             'unconfirmed')
            self.assertIsNone(bystander.poll(), 'never adopted from its command line, lock held')
        finally:
            os.close(held)                                           # and later released
        manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)
        self.assertIsNone(bystander.poll(), 'never adopted from its command line, lock released')

    def test_an_older_supervisors_stop_with_no_verified_claude_is_never_called_stopped(self):
        self.legacy = ['legacy']
        manager, run_id, native = self.start('fictional-detach')
        with mock.patch.object(claude_managed.ManagedClaude, '_verified_claude',
                               staticmethod(lambda run_dir: (None, None, None))):   # Claude not recognisable
            result = manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)
        self.assertEqual((result['state'], result['ownerStop']['outcome']), ('exited', 'unconfirmed'))
        for name in ('grandchild', 'detached'):
            self.assertTrue(alive(self.started[name]), name + ' still runs, unseen and unsignalled')
        self.assertEqual(manager.status(run_id)['ownerStop']['outcome'], 'unconfirmed')

    def test_a_process_id_that_names_another_process_is_never_signalled(self):
        manager, run_id, native = self.start('fictional-linger')
        supervisor = self.supervisors[-1]
        supervisor.kill()
        supervisor.wait(timeout=30)
        bystander = self.bystander()
        recorded = runner.read_native_process(manager._run_dir(run_id))
        self.assertEqual(recorded['pid'], self.started['claude'])
        for forged in (dict(recorded, pid=bystander.pid),                      # the ID now names another process
                       dict(recorded, startedAt=recorded['claimedAt'] - 3600, claimedAt=recorded['claimedAt'] - 3601)):
            with self.subTest(forged=forged), mock.patch.object(runner, 'read_native_process', return_value=forged):
                result = manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)
                self.assertEqual(result['ownerStop']['outcome'], 'unconfirmed')
                self.assertIsNone(bystander.poll(), 'an unverified process is never signalled')
                for name, pid in self.started.items():
                    self.assertTrue(alive(pid), name + ' was not signalled either')

    def test_an_older_supervisors_shutdown_leaves_the_stop_unconfirmed_while_its_tree_runs(self):
        self.legacy = ['legacy']
        manager, run_id, native = self.start('fictional-detach')
        result = manager.stop(run_id, str(uuid.uuid4()), 'c:' + native)
        self.assertEqual((result['state'], result['ownerStop']['outcome']), ('exited', 'unconfirmed'))
        self.assertTrue(gone(self.started['claude']), 'the older supervisor ended Claude itself')
        for name in ('grandchild', 'detached'):
            self.assertTrue(alive(self.started[name]), name + ' is seen, not signalled')
        self.assertEqual(self.supervisors[-1].wait(timeout=30), 0)
        self.end_ourselves('grandchild', 'detached')
        # Claude's group did not end while Motet waited, so what it started meanwhile cannot all be known: the end
        # of the processes first seen is no evidence. Unknown for good, and with Claude gone nothing more to try.
        stop = manager.status(run_id)['ownerStop']
        self.assertEqual((stop['outcome'], stop['claudeEnded']), ('unconfirmed', True))


HELD = r'''import fcntl, json, os, shutil, sys, threading, time, unittest
sys.path.insert(0, %r)
import test_managed_stop_process as fixture
name, outer = sys.argv[1:]
folders = []
def lifeline():                               # the checking test's: if it ends, this run ends at once
    fcntl.flock(os.open(outer, os.O_RDONLY), fcntl.LOCK_SH)
    for folder in folders:
        shutil.rmtree(folder, True)
    os._exit(3)                               # and what it started, on this run's own lifeline
threading.Thread(target=lifeline, daemon=True).start()
class Held(fixture.MacStopTests):
    def setUp(self):
        super().setUp()
        folders.append(str(self.state.parent))
    def test_held(self):
        if name == 'start':
            self.start('fictional-linger')    # in the middle of a test, with a Claude that outlives its input
        else:
            getattr(fixture.MacStopTests, name)(self)     # at the end of a test, before any of its cleanups
        processes = [process.pid for process in self.supervisors + self.bystanders] + list(self.recorded().values())
        print(json.dumps(dict(base=str(self.state.parent), processes=processes)), flush=True)
        time.sleep(60)
unittest.TextTestRunner().run(unittest.TestSuite([Held('test_held')]))
'''


@unittest.skipUnless(MAC, 'a real supervisor and the fictional Claude: macOS, where managed Claude runs on POSIX')
class InterruptedRunTests(unittest.TestCase):
    """Runs of the stop tests, held at a point and then interrupted (their cleanups skipped) or killed."""
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.lifeline = Lifeline(Path(folder) / 'lifeline')
        self.addCleanup(self.lifeline.release)

    def test_a_run_stopped_in_the_middle_of_a_test_leaves_nothing_it_started_running(self):
        self.stop_held(['start'], expected=3)          # supervisor, Claude and Claude's child

    def test_a_run_stopped_at_the_end_of_any_test_before_its_cleanups_leaves_nothing_running(self):
        self.stop_held(sorted(name for name in dir(MacStopTests) if name.startswith('test_')))

    def stop_held(self, names, expected=None):
        for number in (signal.SIGINT, signal.SIGKILL):
            with self.subTest(signal=signal.Signals(number).name):
                runs = [self.held(name) for name in names]                   # side by side
                reached = [self.ready(run, expected) for run in runs]
                for run in runs:
                    os.killpg(run.pid, number)
                for run in runs:
                    run.wait(timeout=30)
                left = end_left([identity for _, started in reached for identity in started])
                for base, _ in reached:
                    shutil.rmtree(base, True)                               # a stopped run cannot remove its folder
                self.assertEqual(left, [], 'a process a stopped run started outlived it')

    def held(self, name):
        run = subprocess.Popen([sys.executable, '-c', HELD % str(HERE), name, str(self.lifeline.path)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        self.addCleanup(run.wait)
        self.addCleanup(lambda: run.poll() is None and run.kill())
        return run

    def ready(self, run, expected):
        """What the held run started that is still running, once it reports it has reached its point."""
        with run.stdout:
            ready, _, _ = select.select([run.stdout], [], [], 120)
            self.assertTrue(ready, 'a held run did not reach its point within 120 seconds')
            line = run.stdout.readline()
        self.assertTrue(line, 'a held run ended before it reached its point')
        held = json.loads(line)
        self.addCleanup(shutil.rmtree, held['base'], True)                 # if this check fails
        rows = tree.table()
        ours = [pid for pid in held['processes'] if tree.alive(rows.get(pid))
                and (held['base'] in rows[pid].command or 'fictional-lifeline' in rows[pid].command)]
        started = [(pid, rows[pid].start) for pid in ours]
        if expected is not None:
            self.assertEqual(len(started), expected, held)
        self.addCleanup(end_left, started, 0)                               # never leak, even when this fails
        return held['base'], started


@unittest.skipIf(os.name == 'nt', 'POSIX process groups and ps')
class ProcessTreeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.lifeline = Lifeline(Path(folder) / 'lifeline')       # what the tests start waits on it
        self.addCleanup(self.lifeline.release)

    def test_the_group_signal_ends_the_group_and_a_process_of_its_own_session_is_only_reported(self):
        waits = sleeper(self.lifeline.path, 60)
        script = ("import fcntl, os, signal, subprocess, sys\n"
                  "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                  "a = subprocess.Popen(%r)\n"
                  "b = subprocess.Popen(%r, start_new_session=True)\n"
                  "print(a.pid, b.pid, flush=True)\n"
                  "signal.alarm(60)\n"
                  "fcntl.flock(os.open(%r, os.O_RDONLY), fcntl.LOCK_SH)\n") % (waits, waits, str(self.lifeline.path))
        root = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, start_new_session=True)
        self.addCleanup(root.wait)
        in_group, own_session = (int(pid) for pid in root.stdout.readline().split())
        root.stdout.close()
        self.addCleanup(lambda: alive(own_session) and os.kill(own_session, signal.SIGKILL))

        def group_signal(number):                   # as the supervisor does: only while root is unreaped
            if root.returncode is None:
                os.killpg(root.pid, number)
        with mock.patch.object(tree.os, 'kill', side_effect=AssertionError('an individual process was signalled')):
            left = tree.end(tree.table()[root.pid], group_signal=group_signal, gentle=.5, firm=2)
        self.assertEqual(root.wait(timeout=5), -signal.SIGKILL)
        self.assertTrue(gone(in_group), 'the group ended')
        self.assertEqual(list(left), [own_session], 'the one in a session of its own is reported, not signalled')
        self.assertTrue(alive(own_session))

    def test_a_target_replaced_after_discovery_receives_nothing(self):
        uid = os.getuid()
        root = tree.Process(500, os.getpid(), 500, uid, 'S', 1000.0, 'fictional-claude')
        child = tree.Process(501, 500, 777, uid, 'S', 1001.0, 'fictional-detached')
        replaced = tree.Process(501, 1, 501, uid, 'S', 2000.0, 'fictional-unrelated-reused-pid')
        reads = iter([{500: root, 501: child}] + [{500: root._replace(stat='Z'), 501: replaced}] * 200)
        groups = []
        clock = iter(range(1000))
        with mock.patch.object(tree.os, 'kill', side_effect=AssertionError('an individual process was signalled')):
            left = tree.end(root, group_signal=groups.append, gentle=1, firm=1, read=lambda: next(reads),
                            clock=lambda: next(clock), sleep=lambda _: None)
        self.assertEqual(groups, [signal.SIGTERM], 'only the group is ever signalled')
        self.assertEqual(left, {}, 'the replacement is not the recorded process: neither signalled nor counted')

    def test_claude_already_reaped_its_tree_is_unknown_and_not_signalled(self):
        script = ("import subprocess, sys\n"
                  "a = subprocess.Popen(%r)\n"
                  "print(a.pid, flush=True)\n") % (sleeper(self.lifeline.path, 60),)
        claude = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, start_new_session=True)
        child = int(claude.stdout.readline())
        claude.stdout.close()
        self.addCleanup(lambda: alive(child) and os.kill(child, signal.SIGKILL))
        claude.wait(timeout=10)                                         # ended and reaped before the stop
        transport = runner.NativeTransport({})
        transport.process = claude
        with mock.patch.object(runner.os, 'killpg', side_effect=AssertionError('a reaped group was signalled')):
            code, survivors = transport.end_tree(gentle=.2, firm=.2)
        self.assertEqual(code, 0)
        self.assertIsNone(survivors, 'what it started can no longer all be seen: unknown, never an empty tree')
        self.assertTrue(alive(child), 'and nothing was signalled')

    def test_an_unreadable_process_table_signals_nothing(self):
        def broken(*args, **kwargs):
            raise OSError('fictional')
        with self.assertRaises(tree.TreeError):
            tree.table(run=broken)


if __name__ == '__main__':
    unittest.main()
