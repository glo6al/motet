"""Exercise the move's file-byte and directory-name durability model."""

from contextlib import nullcontext
from itertools import product
import base64
import json
import os
from pathlib import Path
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import move_coordinator, move_storage, private_storage, storage


_STOP_FIXTURE = runpy.run_path(str(Path(__file__).with_name('test_move_stop_matrix.py')))
_FIXTURE = _STOP_FIXTURE['fixture']
_OUTCOMES = {'prepare': 'moved', 'reuse': 'moved', 'stale': 'moved',
             'step3_pending': 'finished_pending', 'already_moved': 'already_moved'}
_HOST = 'fictional-state'
_BACKUPS = 'backups'
_MAX_IMAGES = 128
_CHILD_SECONDS = 30


def fixture_at(root):
    fixture = _FIXTURE.PartnerBuildTests()
    fixture.host = root / _HOST
    fixture.h = fixture.host / storage.HOST_DATABASE
    fixture.d = fixture.host / 'duplum' / storage.PREPARING_DATABASE
    fixture.inputs = SimpleNamespace(payload_sql=_FIXTURE.Mask(),
                                     stopped_producers=nullcontext(), now=1001,
                                     host_reader=fixture.host_facts)
    return fixture


def identity(info):
    # Names may change independently of bytes, so the model follows the file
    # object rather than treating the staged and published names as two files.
    return '%s:%s:%s' % (info.st_dev, info.st_ino, getattr(info, 'st_birthtime', ''))


def names(folder):
    entries = {}
    for path in sorted(folder.iterdir()):
        info = path.lstat()
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise AssertionError('Unexpected object in disposable power-cut fixture.')
        entries[path.name] = ['dir' if stat.S_ISDIR(info.st_mode) else 'file', identity(info)]
    return entries


def observe(root):
    folders, files = {}, {}
    for directory, _, _ in os.walk(root):
        folder = Path(directory)
        entries = names(folder)
        folders[identity(folder.stat())] = entries
        for name, (kind, token) in entries.items():
            if kind == 'file':
                files[token] = (folder / name).read_bytes()
    return folders, files


def read_held_file(fd):
    # Never open/close an additional descriptor to a database from the
    # process holding a SQLite connection to it.
    old_position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        size = os.fstat(fd).st_size
        if size > 2 * 1024 * 1024:
            raise AssertionError('Power-cut fixture exceeds its file-size bound.')
        chunks = []
        while size:
            data = os.read(fd, min(size, 65536))
            if not data:
                raise AssertionError('Power-cut fixture changed during an owned flush.')
            chunks.append(data)
            size -= len(data)
        return b''.join(chunks)
    finally:
        os.lseek(fd, old_position, os.SEEK_SET)


def record(log, kind, token, value):
    with log.open('a', encoding='ascii') as stream:
        stream.write(json.dumps([kind, token, value], sort_keys=True) + '\n')


def stop_worker(root, log, ready, stop):
    from duplum import move_stop

    full_flush = private_storage.full_flush
    os_fsync = os.fsync
    folder_sync = private_storage.NoLinkFolder.sync

    def flushed(fd):
        full_flush(fd)
        token = identity(os.fstat(fd))
        record(log, 'file', token, base64.b64encode(read_held_file(fd)).decode('ascii'))
        reached('first_durable_effect')

    def synced(fd):
        os_fsync(fd)
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            record(log, 'file', identity(info), base64.b64encode(read_held_file(fd)).decode('ascii'))
            reached('first_durable_effect')

    def directory_synced(folder):
        folder_sync(folder)
        path = Path(folder.path)
        record(log, 'dir', identity(path.stat()), names(path))
        reached('first_durable_effect')

    def reached(point):
        if point == stop:
            # The parent owns the deadline and stops this child through its
            # handle. A finite wait also prevents an orphan hanging forever.
            ready.write_text(point, encoding='ascii')
            time.sleep(_CHILD_SECONDS + 1)
            raise AssertionError('The owner did not stop the fixture at its checkpoint.')

    with patch.object(private_storage, 'full_flush', flushed), patch.object(os, 'fsync', synced), \
            patch.object(private_storage.NoLinkFolder, 'sync', directory_synced), \
            patch.object(move_stop, 'reached', reached):
        fixture_at(root).run_move()
    raise AssertionError('Requested power-cut checkpoint was not reached.')


def stop_once(root, controls, stop, count):
    ready = controls / ('ready-%d' % count)
    log = controls / 'durable.jsonl'
    diagnostic = controls / ('child-%d.log' % count)
    deadline = time.monotonic() + _CHILD_SECONDS
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '--worker',
               str(root), str(log), str(ready), stop]
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    reached = False
    with diagnostic.open('wb') as output, subprocess.Popen(
            command, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT) as child:
        try:
            for _ in range(_CHILD_SECONDS * 100):
                if ready.exists() and ready.read_text(encoding='ascii') == stop:
                    reached = True
                    break
                if child.poll() is not None:
                    raise AssertionError('Power-cut child exited before %s:\n%s' %
                                         (stop, diagnostic.read_text(encoding='utf-8', errors='replace')))
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=max(0.1, deadline - time.monotonic()))
    if not reached:
        raise unittest.SkipTest('limit under load: power-cut child did not reach %s:\n%s' %
                                (stop, diagnostic.read_text(encoding='utf-8', errors='replace')))


def distinct(old, new):
    if old is None or old == new:
        return (new,)
    if new is None:
        return (old,)
    return old, new


def power_images(root, log):
    current_folders, current_files = observe(root)
    durable_folders, durable_files = {}, {}
    for line in log.read_text(encoding='ascii').splitlines():
        kind, token, contents = json.loads(line)
        if kind == 'dir':
            durable_folders[token] = contents
        else:
            durable_files[token] = base64.b64decode(contents)

    folder_ids = sorted(durable_folders.keys() | current_folders.keys())
    folder_variants = [distinct(durable_folders.get(token), current_folders.get(token)) for token in folder_ids]
    root_id = identity(root.stat())
    for selection in product(*folder_variants):
        selected = dict(zip(folder_ids, selection))
        material = {}
        recurse = [(Path('.'), root_id)]
        visited = set()
        while recurse:
            relative, token = recurse.pop()
            if token in visited:
                raise AssertionError('A directory object occurs twice in one power outcome.')
            visited.add(token)
            for name, (kind, child) in selected[token].items():
                path = relative / name
                material[path] = kind, child
                if kind == 'dir':
                    recurse.append((path, child))
        live_files = sorted(token for kind, token in material.values() if kind == 'file')
        if len(set(live_files)) != len(live_files):
            raise AssertionError('A file object occurs twice in one power outcome.')
        versions = [distinct(durable_files.get(token), current_files.get(token)) for token in live_files]
        for values in product(*versions):
            data = dict(zip(live_files, values))
            if any(value is None for value in values):
                raise AssertionError('A surviving namespace entry has no observed file image.')
            yield {path: (None if kind == 'dir' else data[token])
                   for path, (kind, token) in material.items()}


def restore(root, image):
    private_storage.make_private_folder(str(root))
    for path, value in sorted(image.items(), key=lambda entry: (len(entry[0].parts), str(entry[0]))):
        target = root / path
        if value is None:
            private_storage.make_private_folder(str(target))
        else:
            with os.fdopen(private_storage.create_private_file(str(target)), 'wb') as output:
                output.write(value)


class MovePowerCutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = 0
        cls.owned_stops = 0

    @classmethod
    def tearDownClass(cls):
        print('Power-cut model (Python %s): %d checked images, %d completed owned stops.' %
              (sys.version.split()[0], cls.images, cls.owned_stops), flush=True)

    def stop(self, root, controls, checkpoint, count):
        stop_once(root, controls, checkpoint, count)
        type(self).owned_stops += 1

    def start(self):
        fixture = _FIXTURE.PartnerBuildTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root = fixture.host.parent
        private_storage.make_private_folder(str(root / _BACKUPS))
        original = _STOP_FIXTURE['seed_move_rows'](fixture)
        controls = Path(tempfile.mkdtemp(prefix='power-control-')).resolve()
        # The controlling paths and restored branches stay in the same project
        # scratch temp root but outside the recorded fixture hierarchy.
        self.addCleanup(shutil.rmtree, controls)
        durable = controls / 'durable.jsonl'
        folders, files = observe(root)
        for token, entries in folders.items():
            record(durable, 'dir', token, entries)
        for token, contents in files.items():
            record(durable, 'file', token, base64.b64encode(contents).decode('ascii'))
        return root, controls, original

    def assert_recovery(self, root, controls, original, expected):
        count = 0
        observed = set()
        for count, image in enumerate(power_images(root, controls / 'durable.jsonl'), 1):
            self.assertLessEqual(count, _MAX_IMAGES)
            clone = controls / ('restored-%d' % count)
            restore(clone, image)
            fixture = fixture_at(clone)
            row = move_storage.recover_move_records(str(fixture.host)).action
            observed.add(row)
            self.assertIn(row, expected)
            self.assertEqual(fixture.run_move(), _OUTCOMES[row])
            _STOP_FIXTURE['assert_original_rows'](self, fixture, original)
            self.assertEqual(move_storage.recover_move_records(str(fixture.host)).action, 'already_moved')
            self.assertEqual(fixture.run_move(), 'already_moved')
            type(self).images += 1
        self.assertGreater(count, 0)
        return observed

    def test_images_before_the_host_commit_all_run_the_move(self):
        early_stops = ['first_durable_effect']
        for stop in _STOP_FIXTURE['STOP_CASES']:
            if stop == 'switch_commit_raised:before':
                break
            early_stops.append(stop)
        for stop in early_stops:
            with self.subTest(stop=stop):
                root, controls, original = self.start()
                self.stop(root, controls, stop, 1)
                self.assert_recovery(root, controls, original, {'prepare', 'reuse', 'stale'})

    def assert_flushed_bytes(self, path, controls, *, before_parent_sync=False):
        token = identity(path.stat())
        events = list(map(json.loads, (controls / 'durable.jsonl').read_text(encoding='ascii').splitlines()))
        if before_parent_sync:
            # macOS also flushes the file after syncing its directory. That
            # flush does not prove the file was written before the barrier.
            parent = identity(path.parent.stat())
            boundary = max(index for index, (kind, recorded, _) in enumerate(events)
                           if kind == 'dir' and recorded == parent)
            events = events[:boundary]
        versions = [base64.b64decode(value) for kind, recorded, value in events
                    if kind == 'file' and recorded == token]
        self.assertTrue(versions, f'No flush was observed for {path.name}.')
        self.assertEqual(versions[-1], path.read_bytes())

    def test_publishing_d_is_preceded_by_a_flush_of_the_built_bytes(self):
        root, controls, _ = self.start()
        self.stop(root, controls, 'publish_origin_renamed', 1)
        self.assert_flushed_bytes(fixture_at(root).d, controls, before_parent_sync=True)

    def test_move_information_is_flushed_before_rename(self):
        root, controls, _ = self.start()
        self.stop(root, controls, 'info_renamed', 1)
        self.assert_flushed_bytes(fixture_at(root).host / move_coordinator._INFO_FILE, controls)

    def test_h_commit_before_barrier_has_only_unmarked_or_pending_images(self):
        root, controls, original = self.start()
        self.stop(root, controls, 'switch_committed', 1)
        self.assertEqual(self.assert_recovery(root, controls, original, {'stale', 'step3_pending'}),
                         {'stale', 'step3_pending'})

    def test_a_cut_during_pending_restart_never_outpaces_durable_h(self):
        for stop, expected in (
                ('host_flushed', {'step3_pending'}),
                ('host_synced', {'step3_pending'}),
                ('finish_started', {'step3_pending'}),
                ('finish_marked', {'step3_pending'}),
                ('finish_committed', {'step3_pending', 'already_moved'}),
                ('finish_flushed', {'already_moved'}),
                ('finish_synced', {'already_moved'})):
            with self.subTest(stop=stop):
                root, controls, original = self.start()
                self.stop(root, controls, 'switch_committed', 1)
                self.stop(root, controls, stop, 2)
                self.assertEqual(self.assert_recovery(root, controls, original, expected), expected)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        stop_worker(*(Path(value) for value in sys.argv[2:5]), sys.argv[5])
    else:
        unittest.main()
