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
end reaches them. Instead every process a test starts (Claude, what Claude starts, bystanders) waits on the test's
lifeline: a file the test process holds locked. The lock is released at the test's cleanup or when the test process
ends in any way, killed or interrupted before its cleanups, and each of them then ends (Claude with its own group); a
lifeline already gone when a process comes to wait on it ends it too. A supervisor ends when its Claude does, as the
real one does. Each of Claude, its child and its detached process also waits on a lock of its own, which the test
releases to end that one process. Cleanup never signals a process by its number: direct children are ended through
their handles, everything else through its lifeline, and anything still running is reported, not signalled. A
focused run that starts every kind of process is stopped in each way, before and after its processes are waiting,
and is checked to leave none. (A run killed before its cleanups can still leave its folder, with no process in it.)

Run: python3 tests/test_managed_stop_process.py
"""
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

# How every process a test starts waits on a lifeline (no '%' here: the scripts below are %-formatted).
WAIT_ON = r'''import fcntl, os, signal, sys, threading, time


def _lifeline_wait(path, then, ready=False):
    """Block until this lifeline is released, then call then(); a lifeline already gone means its test has gone."""
    if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(path)), 'fictional-late')):
        time.sleep(3)                                  # a process not yet waiting when its test ends
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        then()
        return
    if ready:                                          # beside the lifeline: this process is waiting on it
        try:
            os.close(os.open(path + '.ready.' + str(os.getpid()), os.O_WRONLY | os.O_CREAT, 0o600))
        except OSError:
            pass
    fcntl.flock(fd, fcntl.LOCK_SH)
    then()
'''

# A process that waits: it ends when any of its lifelines is released or gone, or after its own time (SIGALRM).
SLEEPER = WAIT_ON + r'''
signal.alarm(int(sys.argv[1]))
paths = sys.argv[2:sys.argv.index('--')] if '--' in sys.argv else sys.argv[2:]
for n, path in enumerate(paths):
    threading.Thread(target=_lifeline_wait, args=(path, lambda: os._exit(0)), kwargs=dict(ready=n == 0),
                     daemon=True).start()
threading.Event().wait()
'''


def sleeper(seconds, *lifelines, then=()):
    """Its command line: the lifelines, then (after '--') anything it should also name."""
    return [sys.executable, '-c', SLEEPER, str(seconds), *map(str, lifelines)] + (['--', *then] if then else [])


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
CLAUDE_LIFELINE = WAIT_ON + (      # module level: main() makes 'signal' a local name of its own
    "\n\ndef _end_group():\n"
    "    os.killpg(0, signal.SIGKILL)\n"
    "\n\ndef _end_self():\n"
    "    os.kill(os.getpid(), signal.SIGKILL)\n"
    "\n\ndef main():\n"
    "    # The test's lifeline ends Claude and its group; its own lock ends Claude alone.\n"
    "    threading.Thread(target=_lifeline_wait, args=(os.path.abspath('fictional-lifeline'), _end_group),\n"
    "                     kwargs=dict(ready=True), daemon=True).start()\n"
    "    threading.Thread(target=_lifeline_wait, args=(os.path.abspath('fictional-end-claude'), _end_self),\n"
    "                     daemon=True).start()\n")
SLEEP_120 = "[sys.executable, '-c', 'import time; time.sleep(120)']"
WAITS_120 = ("[sys.executable, '-c', %r, '120', os.path.abspath('fictional-lifeline'), "
             "os.path.abspath('fictional-end-%s')]")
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
    assert source.count(SLEEP_120) == 2                # the grandchild's, then the detached one's
    source = source.replace(SLEEP_120, WAITS_120 % (SLEEPER, 'grandchild'), 1)
    return source.replace(SLEEP_120, WAITS_120 % (SLEEPER, 'detached'), 1)


SUPERVISOR = r'''import sys
sys.path.insert(0, %r)
import claude_managed_runner as runner
runner.PINNED_SHA256 = sys.argv[2]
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


def named_identities(named):
    rows = tree.table()
    return {name: (pid, rows[pid].start) for name, pid in named.items() if pid in rows}


def still_running(started, seconds=10):
    """Wait, bounded, for these processes to end and return those still running. Nothing is signalled: a number
    can name another process by the time a signal would reach it."""
    deadline = time.monotonic() + seconds
    while True:
        rows = tree.table()
        left = [identity for identity in started if running(identity, rows)]
        if not left or time.monotonic() > deadline:
            return left
        time.sleep(.05)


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
        """No process the class started still runs (reported, not signalled). Blind spots: start times are read to
        the second, so a number taken by a new process within the same second is reported as still running; a
        process that ended before it was recorded is not checked; only this class's processes are; and an
        unreadable process table fails the check rather than passing it."""
        left = still_running(cls.everything)
        if left:
            raise AssertionError('processes the tests started outlived them: %r' % left)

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
        self.ends = {name: Lifeline(self.project / ('fictional-end-' + name)) for name in ('claude', 'grandchild',
                                                                                           'detached')}
        self.identity = {}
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
            if not self.identity:                          # a test that failed in its start: what Claude recorded
                self.identity = named_identities(self.recorded())
                self.everything.extend(self.identity.values())
        finally:
            for lifeline in [getattr(self, 'lifeline', None), *getattr(self, 'ends', {}).values()]:
                if lifeline is not None:
                    lifeline.release()                     # everything still waiting on it ends
            for process in self.supervisors:               # direct children, ended through their handles
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=30)
        left = still_running(self.identity.values())
        if left:
            raise AssertionError('processes the test started outlived it: %r' % left)

    def bystander(self, *args):
        """A process of a session of its own that is not part of the run (``args`` follow its lifeline)."""
        process = subprocess.Popen(sleeper(60, self.lifeline.path, then=args), stdin=subprocess.DEVNULL,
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
        """The test ends its own fictional processes, as the owner would with the Terminal command: each ends itself
        with SIGKILL when the test releases its own lock (never a signal by number from the test)."""
        for name in names:
            self.ends[name].release()
        for name in names:
            self.assertEqual(still_running([self.identity[name]]), [], name)

    def spawn(self, run_dir):
        """The supervisor's start as spawn_runner makes it (its own session, no inherited streams)."""
        process = subprocess.Popen([sys.executable, str(self.supervisor), str(run_dir), self.sha] + self.legacy,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True, close_fds=True)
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
        self.identity = named_identities(self.started)
        self.assertEqual(set(self.identity), set(self.started), 'every recorded process is running')
        self.everything.extend(self.identity.values())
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


HELD = WAIT_ON + r'''
import json, shutil, unittest
sys.path.insert(0, %r)
import test_managed_stop_process as fixture
late, outer = sys.argv[1] == 'late', sys.argv[2]
folders = []
def checker_gone():                           # the checking test has ended: remove the folder, then end at once
    for folder in folders:
        shutil.rmtree(folder, True)
    os._exit(3)                               # what this run started ends on this run's own lifeline
threading.Thread(target=_lifeline_wait, args=(outer, checker_gone), daemon=True).start()
class Held(fixture.MacStopTests):
    def setUp(self):
        super().setUp()
        folders.append(str(self.state.parent))
    def test_held(self):
        if late:                              # its processes are not yet waiting on their lifelines when stopped
            (self.project / 'fictional-late').write_text('')
        self.start('fictional-detach', 'fictional-linger')     # supervisor, Claude, its child, a detached one
        self.bystander()
        waiting = [process.pid for process in self.bystanders] + list(self.started.values())
        processes = [process.pid for process in self.supervisors] + waiting
        ready = str(self.lifeline.path) + '.ready.'
        deadline = time.monotonic() + 30
        while not late and {int(n.rsplit('.', 1)[1]) for n in map(str, self.project.iterdir())
                            if n.startswith(ready)} != set(waiting):
            if time.monotonic() > deadline:
                raise SystemExit('fictional processes did not reach their lifelines')
            time.sleep(.02)
        print(json.dumps(dict(base=str(self.state.parent), processes=processes)), flush=True)
        time.sleep(60)
unittest.TextTestRunner().run(unittest.TestSuite([Held('test_held')]))
'''


@unittest.skipUnless(MAC, 'a real supervisor and the fictional Claude: macOS, where managed Claude runs on POSIX')
class InterruptedRunTests(unittest.TestCase):
    '''A run that starts every kind of fictional process, stopped once in each way: interrupted (its cleanups
    skipped), killed, or left behind by its own test's end (it removes its folder first), with its processes already
    waiting on their lifelines or not yet.'''
    CASES = (('ready', 'SIGINT'), ('ready', 'SIGKILL'), ('ready', 'checker'), ('late', 'SIGKILL'), ('late', 'checker'))

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.folder), True)

    def test_a_run_stopped_in_any_way_leaves_nothing_it_started_running(self):
        runs = [self.held(n, *case) for n, case in enumerate(self.CASES)]          # side by side
        reached = [self.ready(run) for run in runs]
        for (case, run, lifeline), _ in zip(runs, reached):
            if case[1] == 'checker':
                lifeline.release()
            else:
                os.killpg(run.pid, getattr(signal, case[1]))  # its session, led by an unreaped child of this test
        for (case, run, _), (base, started) in zip(runs, reached):
            run.wait(timeout=30)
            with self.subTest(case=case):
                self.assertEqual(len(started), 5, 'supervisor, Claude, its child, the detached one, a bystander')
                self.assertEqual(still_running(started), [], 'a process the stopped run started outlived it')
                if case[1] == 'checker':
                    self.assertFalse(os.path.exists(base), 'the run removed its folder before it ended')
            shutil.rmtree(base, True)                     # a stopped run cannot remove its folder

    def held(self, n, mode, way):
        lifeline = Lifeline(self.folder / ('lifeline-%d' % n))
        self.addCleanup(lifeline.release)
        run = subprocess.Popen([sys.executable, '-B', '-c', HELD % str(HERE), mode, str(lifeline.path)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        self.addCleanup(run.wait)
        self.addCleanup(lambda: run.poll() is None and run.kill())                  # through its handle
        return (mode, way), run, lifeline

    def ready(self, held):
        '''What the held run started that is still running and names its own folder, once it reports.'''
        _, run, _ = held
        with run.stdout:
            ready, _, _ = select.select([run.stdout], [], [], 120)
            self.assertTrue(ready, 'a held run did not start its processes within 120 seconds')
            line = run.stdout.readline()
        self.assertTrue(line, 'a held run ended before it started its processes')
        report = json.loads(line)
        self.addCleanup(shutil.rmtree, report['base'], True)                 # if this check fails
        rows = tree.table()
        started = [(pid, rows[pid].start) for pid in report['processes']
                   if tree.alive(rows.get(pid)) and report['base'] in rows[pid].command]
        return report['base'], started


@unittest.skipIf(os.name == 'nt', 'POSIX process groups and ps')
class ProcessTreeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.waiting = []                                          # what must have ended once the lifeline goes
        self.addCleanup(lambda: self.assertEqual(still_running(self.waiting), [], 'a process outlived its test'))
        self.lifeline = Lifeline(Path(folder) / 'lifeline')       # what the tests start waits on it
        self.addCleanup(self.lifeline.release)

    def test_the_group_signal_ends_the_group_and_a_process_of_its_own_session_is_only_reported(self):
        waits = sleeper(60, self.lifeline.path)
        script = WAIT_ON + ("import subprocess\n"
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                            "a = subprocess.Popen(%r)\n"
                            "b = subprocess.Popen(%r, start_new_session=True)\n"
                            "print(a.pid, b.pid, flush=True)\n"
                            "signal.alarm(60)\n"
                            "_lifeline_wait(%r, lambda: os._exit(0))\n") % (waits, waits, str(self.lifeline.path))
        root = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, start_new_session=True)
        self.addCleanup(root.wait)
        in_group, own_session = (int(pid) for pid in root.stdout.readline().split())
        root.stdout.close()
        self.waiting += identities([own_session])        # ends with this test's lifeline, reported if it does not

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
                  "print(a.pid, flush=True)\n") % (sleeper(60, self.lifeline.path),)
        claude = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, start_new_session=True)
        child = int(claude.stdout.readline())
        claude.stdout.close()
        self.waiting += identities([child])              # ends with this test's lifeline, reported if it does not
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
