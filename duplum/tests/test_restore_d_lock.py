"""One retained child challenges D at restore and undo receipt/move boundaries."""
from contextlib import ExitStack
import _thread
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / 'src')]
from duplum import backup_files as files, private_storage as private, restore_engine as engine
from duplum import restore_journal as journal, storage

MAX_COMMANDS = 512


def publish(folder, name, value):
    temporary = name + '.preparing'
    files.write(folder, temporary, (json.dumps(value, sort_keys=True) + '\n').encode())
    private.publish_no_replace(folder, temporary, folder, name)


def probe_child(mailbox_path, root_path, token, identity, deadline):
    def blocked(*args, **options):raise AssertionError('The D-lock probe permits no threads or descendants')
    def audit(event, arguments):
        if event in ('subprocess.Popen', 'os.fork', 'os.forkpty', 'os.exec', 'os.posix_spawn',
                     'os.system', '_thread.start_new_thread', '_thread.start_joinable_thread'):
            blocked()
    sys.addaudithook(audit)
    with ExitStack() as guards:
        guards.enter_context(patch.object(threading.Thread, 'start', blocked))
        guards.enter_context(patch.object(subprocess, 'Popen', blocked))
        for name in ('start_new_thread', 'start_joinable_thread'):
            if hasattr(_thread, name):guards.enter_context(patch.object(_thread, name, blocked))
        for name in ('fork', 'forkpty', 'posix_spawn', 'posix_spawnp', 'system', 'popen',
                     'spawnl', 'spawnle', 'spawnlp', 'spawnlpe', 'spawnv', 'spawnve', 'spawnvp', 'spawnvpe',
                     'execl', 'execle', 'execlp', 'execlpe', 'execv', 'execve', 'execvp', 'execvpe'):
            if hasattr(os, name):guards.enter_context(patch.object(os, name, blocked))
        if threading.active_count() != 1:raise AssertionError('Expected one probe thread')
        with private.open_folder(mailbox_path, private=True, listing=True, writable=True) as mailbox:
            publish(mailbox, 'ready.json', dict(token=token, pid=os.getpid()))
            for sequence in range(1, MAX_COMMANDS + 1):
                command = 'command-%04d.json' % sequence
                while True:
                    if time.monotonic() >= deadline:raise AssertionError('D-lock child deadline expired')
                    try:
                        value = json.loads(files.read(mailbox, command, 65536))
                        break
                    except FileNotFoundError:
                        time.sleep(.005)
                if value.get('token') != token or value.get('sequence') != sequence:
                    raise AssertionError('D-lock command identity changed')
                if value.get('action') == 'stop':
                    publish(mailbox, 'ack-%04d.json' % sequence, dict(token=token, sequence=sequence, stopped=True))
                    return
                if set(value) != {'token', 'sequence', 'action', 'identity', 'phase', 'point', 'relative'} or value['action'] != 'probe':
                    raise AssertionError('Unexpected D-lock command')
                with private.open_folder(root_path, private=True) as root:
                    if list(root.identity()[:2]) != identity:raise AssertionError('D-lock root changed')
                    with root.folder('duplum', private=True) as partner:
                        checked = partner.open(storage.LOCK_FILE, private=True, single_link=True)
                        try:named = list(private.file_identity(checked)[:2])
                        finally:os.close(checked)
                        fd = private.open_private_rw(os.path.join(partner.path, storage.LOCK_FILE))
                        try:
                            observed = list(private.file_identity(fd)[:2])
                            if observed != named or observed != value['identity']:
                                raise AssertionError('D-lock identity differs from the held/current file')
                            if private.try_lock(fd):
                                raise AssertionError('D lock was released at '+value['phase']+':'+value['point'])
                        finally:private.close_lock(fd)
                publish(mailbox, 'ack-%04d.json' % sequence,
                        dict(value, pid=os.getpid(), locked=True))
            raise AssertionError('D-lock command limit reached without stop')


class DLockBoundaryTests(unittest.TestCase):
    def test_one_child_challenges_every_restore_and_undo_receipt_and_move(self):
        self.assertEqual(threading.active_count(), 1)
        started = time.monotonic()
        deadline = started + 30
        work_deadline = deadline - 2  # Reserve bounded time to reap the one owned child.
        self.addCleanup(lambda: self.assertLess(time.monotonic(), deadline, 'D-lock cleanup exceeded the whole-case deadline'))
        fixture = runpy.run_path(str(HERE / 'test_restore_split.py'))['SplitRestoreTests']()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        mailbox_path = fixture.root.parent / 'fictional-lock-probe'
        private.make_private_folder(str(mailbox_path))
        token = os.urandom(16).hex()
        with private.open_folder(str(fixture.root), private=True) as root:
            identity = list(root.identity()[:2])
        child = None
        sequence = 0
        observations = []
        phase = ['restore']
        with private.open_folder(str(mailbox_path), private=True, listing=True, writable=True) as mailbox:
            log_fd = mailbox.create('child.log')
            with os.fdopen(log_fd, 'w') as output:
                try:
                    child = subprocess.Popen([sys.executable, '-I', '-S', '-B', str(Path(__file__).resolve()),
                        '--d-lock-child', str(mailbox_path), str(fixture.root), token,
                        json.dumps(identity), str(work_deadline)], stdout=output, stderr=subprocess.STDOUT)
                    def receive(name):
                        while True:
                            if time.monotonic() >= work_deadline:self.fail('D-lock whole-case deadline expired')
                            try:
                                return json.loads(files.read(mailbox, name, 65536))
                            except FileNotFoundError:
                                if child.poll() is not None:
                                    output.flush()
                                    self.fail('D-lock child exited before acknowledgement: '+files.read(mailbox, 'child.log').decode(errors='replace'))
                                time.sleep(.005)
                    self.assertEqual(receive('ready.json'), dict(token=token, pid=child.pid))
                    def challenge(held, point, relative):
                        nonlocal sequence
                        held.verify()
                        descriptor = next(fd for _, name, fd, _ in held._locks if name == storage.LOCK_FILE)
                        sequence += 1
                        self.assertLess(sequence, MAX_COMMANDS, 'Reserve one command for stop')
                        command = dict(token=token, sequence=sequence, action='probe',
                                       identity=list(private.file_identity(descriptor)[:2]),
                                       phase=phase[0], point=point, relative=relative)
                        publish(mailbox, 'command-%04d.json' % sequence, command)
                        acknowledged = receive('ack-%04d.json' % sequence)
                        self.assertEqual(acknowledged, dict(command, pid=child.pid, locked=True))
                        observations.append(command)
                    original_append, original_move = journal.append_receipt, engine._move
                    def appended(held, session, operation, relative, metadata):
                        challenge(held, 'receipt.before:' + operation, relative)
                        result = original_append(held, session, operation, relative, metadata)
                        challenge(held, 'receipt.after:' + operation, relative)
                        return result
                    def moved(held, session, operation, relative, metadata):
                        challenge(held, 'move.before:' + operation, relative)
                        result = original_move(held, session, operation, relative, metadata)
                        challenge(held, 'move.after:' + operation, relative)
                        return result
                    original = fixture.snapshot()
                    with patch.object(journal, 'append_receipt', appended), patch.object(engine, '_move', moved):
                        self.assertEqual(fixture.mechanic.restore(fixture.image)['stage'], 'placed')
                        phase[0] = 'undo'
                        self.assertEqual(fixture.mechanic.undo()['stage'], 'undone')
                    self.assertEqual(fixture.snapshot(), original)
                    self.assertGreater(len(observations), 40, 'Expected receipt and move challenges in both phases')
                    for name in ('restore', 'undo'):
                        selected = [item for item in observations if item['phase'] == name]
                        self.assertGreaterEqual(len(selected), 20, name)
                        for point in ('receipt.before:', 'receipt.after:', 'move.before:', 'move.after:'):
                            self.assertTrue(any(item['point'].startswith(point) for item in selected), (name, point))
                    sequence += 1
                    self.assertLessEqual(sequence, MAX_COMMANDS)
                    publish(mailbox, 'command-%04d.json' % sequence,
                            dict(token=token, sequence=sequence, action='stop'))
                    self.assertEqual(receive('ack-%04d.json' % sequence),
                                     dict(token=token, sequence=sequence, stopped=True))
                    code = child.wait(timeout=max(.001, deadline - time.monotonic()))
                    self.assertEqual(code, 0, 'The one retained D-lock child did not exit successfully')
                    self.assertLess(time.monotonic(), deadline, 'D-lock whole-case deadline expired')
                    self.assertEqual(threading.active_count(), 1)
                finally:
                    if child is not None:
                        if child.poll() is None:child.kill()
                        try:
                            child.wait(timeout=max(.001, deadline - time.monotonic()))
                        except subprocess.TimeoutExpired:
                            self.fail('The retained D-lock child was not reaped by the case deadline')


if __name__ == '__main__':
    if sys.argv[1:2] == ['--d-lock-child']:
        probe_child(sys.argv[2], sys.argv[3], sys.argv[4], json.loads(sys.argv[5]), float(sys.argv[6]))
    else:
        unittest.main()
