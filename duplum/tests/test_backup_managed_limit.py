"""Explicit maximum-shape backup proof; ordinary discovery never builds it."""
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import unittest
from unittest.mock import patch

from duplum import backup, backup_files as files, backup_layout as layout, private_storage as private, storage

PROJECT = Path(__file__).resolve().parents[2]
FIXTURE_BASE = PROJECT / 'archive/scratch/r1b-managed-phases'
PHASES = ('prepare', 'make', 'verify', 'onepast')


def run_name(index):
    return '{:08x}-0000-4000-8000-000000000000'.format(index)


class DescriptorBudget:
    """Enforce POSIX's whole-case bound, or track Windows CRT descriptors."""
    def __enter__(self):
        self.stack = ExitStack()
        if os.name != 'nt':
            import resource
            prior = resource.getrlimit(resource.RLIMIT_NOFILE)
            cap = 63 if prior[0] == resource.RLIM_INFINITY else min(63, prior[0])
            resource.setrlimit(resource.RLIMIT_NOFILE, (cap, prior[1]))
            self.stack.callback(resource.setrlimit, resource.RLIMIT_NOFILE, prior)
            self.metrics = dict(descriptor_kind='POSIX enforced descriptor limit', descriptor_bound=cap)
        else:
            import msvcrt
            active = set()
            for fd in range(8192):
                try:
                    msvcrt.get_osfhandle(fd)
                except (OSError, ValueError):
                    continue
                active.add(fd)
            self.metrics = dict(descriptor_kind='Windows tracked CRT descriptors; raw folder HANDLEs excluded', descriptor_peak=len(active))
            original_fd, original_close = private._win_fd, os.close
            def opened(*args, **kwargs):
                fd = original_fd(*args, **kwargs)
                active.add(fd)
                self.metrics['descriptor_peak'] = max(self.metrics['descriptor_peak'], len(active))
                if self.metrics['descriptor_peak'] >= 64:
                    original_close(fd)
                    active.discard(fd)
                    raise AssertionError('The CRT descriptor budget reached 64')
                return fd
            def closed(fd):
                result = original_close(fd)
                active.discard(fd)
                return result
            self.stack.enter_context(patch.object(private, '_win_fd', opened))
            self.stack.enter_context(patch.object(os, 'close', closed))
        return self

    def __exit__(self, *args):
        return self.stack.__exit__(*args)


def peak_rss_bytes():
    if os.name != 'nt':
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return value if sys.platform == 'darwin' else value * 1024
    import ctypes
    from ctypes import wintypes
    class Counters(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ('PeakWorkingSetSize', 'WorkingSetSize',
            'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
            'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    api = ctypes.WinDLL('psapi', use_last_error=True)
    api.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not api.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise OSError(ctypes.get_last_error(), 'GetProcessMemoryInfo failed')
    return counters.PeakWorkingSetSize


def phase(name, started, **counts):
    print('MANAGED_LIMIT_PHASE ' + json.dumps(dict(phase=name, seconds=time.monotonic()-started,
          peak_rss_bytes=peak_rss_bytes(), **counts), sort_keys=True), flush=True)


def canonical(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'))+'\n').encode()


def read_json(folder, name):
    raw = files.read(folder, name, limit=65536)
    value = json.loads(raw)
    if canonical(value) != raw:
        raise AssertionError('A phase record is not canonical')
    return value, raw


def fixture_write(path, raw):
    fd = private.create_private_file(str(path))
    try:
        files.write_all(fd, raw)
        private.sync_file(fd)
    finally:
        os.close(fd)


def fixture_database(path):
    fixture_write(path, b'')
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE fictional(value TEXT)')
        db.execute("INSERT INTO fictional VALUES ('fictional delivery')")
    fd = private.open_private_rw(str(path))
    try:
        private.sync_file(fd)
    finally:
        os.close(fd)


def payload(name):
    return b'' if name in ('run.lock', layout.REGISTRY_LOCK) else ('fictional '+name).encode('ascii')


@unittest.skipUnless(os.environ.get('DUPLUM_BACKUP_FULL_MANAGED') == '1',
                     'Explicit four-child 4,096-run maximum-shape proof only')
class ManagedLimitTests(unittest.TestCase):
    def test_maximum_managed_inventory_phase(self):
        selected = os.environ.get('DUPLUM_BACKUP_MANAGED_PHASE')
        self.assertIn(selected, PHASES)
        location = Path(os.environ.get('DUPLUM_BACKUP_MANAGED_FIXTURE', ''))
        self.assertTrue(location.is_absolute())
        self.assertEqual(location.parent, FIXTURE_BASE)
        self.assertEqual(location.parent.resolve(strict=True), FIXTURE_BASE.resolve(strict=True))
        self.assertRegex(location.name, r'run-[0-9a-f]{32}\Z')
        self.assertEqual(location.resolve(strict=True), location)
        with DescriptorBudget() as budget, private.open_folder(str(location), private=True, listing=True, writable=True) as folder:
            owner, _ = read_json(folder, 'owner.json')
            self.assertIsInstance(owner, dict)
            self.assertEqual(set(owner), {'version', 'token', 'fixture_identity', 'project_identity', 'runtime'})
            self.assertIs(type(owner['version']), int)
            self.assertEqual(owner['version'], 1)
            self.assertRegex(owner['token'], r'[0-9a-f]{32}\Z')
            self.assertEqual(owner['token'], os.environ.get('DUPLUM_BACKUP_MANAGED_TOKEN'))
            self.assertEqual(owner['fixture_identity'], list(folder.identity()[:2]))
            with private.open_folder(str(PROJECT)) as project:
                self.assertEqual(owner['project_identity'], list(project.identity()[:2]))
            self.assertEqual(owner['runtime'], os.environ.get('DUPLUM_BACKUP_MANAGED_RUNTIME'))
            self.assertEqual(layout.MAX_MANAGED_INVENTORY, 32772)
            self.folder, self.owner = folder, owner
            self.state = location / 'state'
            index = PHASES.index(selected)
            previous = None
            if index:
                previous, raw = self.receipt(PHASES[index-1])
                previous_digest = hashlib.sha256(raw).hexdigest()
                self.assertEqual(previous['details']['state_identity'], self.state_identity())
            else:
                previous_digest = None
            self.assertNotIn('phase-'+selected+'.json', folder.names())
            started = time.monotonic()
            phase(selected+'_begin', started)
            handlers = {'prepare': self.prepare, 'make': self.make,
                        'verify': self.verify, 'onepast': self.onepast}
            details = handlers[selected](started, previous)
            self.assertLess(budget.metrics.get('descriptor_peak', budget.metrics.get('descriptor_bound')), 64)
            metrics = dict(seconds=time.monotonic()-started, peak_rss_bytes=peak_rss_bytes(), **budget.metrics)
            record = dict(version=1, token=owner['token'], fixture_identity=owner['fixture_identity'],
                          phase=selected, previous_sha256=previous_digest, details=details, metrics=metrics)
            files.write(folder, 'phase-'+selected+'.json', canonical(record))
            folder.sync()
            print('MANAGED_LIMIT_METRICS '+json.dumps(dict(phase=selected, **metrics), sort_keys=True), flush=True)

    def state_identity(self):
        with self.folder.folder('state', private=True) as held:
            return list(held.identity()[:2])

    def receipt(self, selected):
        value, raw = read_json(self.folder, 'phase-'+selected+'.json')
        self.assertIsInstance(value, dict)
        self.assertEqual(set(value), {'version', 'token', 'fixture_identity', 'phase',
                                     'previous_sha256', 'details', 'metrics'})
        self.assertIs(type(value['version']), int)
        self.assertEqual(value['version'], 1)
        self.assertEqual(value['phase'], selected)
        self.assertEqual(value['token'], self.owner['token'])
        self.assertEqual(value['fixture_identity'], self.owner['fixture_identity'])
        self.assertIsInstance(value['details'], dict)
        self.assertIsInstance(value['metrics'], dict)
        index = PHASES.index(selected)
        if index:
            _, prior_raw = self.receipt(PHASES[index-1])
            self.assertEqual(value['previous_sha256'], hashlib.sha256(prior_raw).hexdigest())
        else:
            self.assertIsNone(value['previous_sha256'])
        return value, raw

    def backup_path(self, previous):
        name = previous['details']['backup_name']
        self.assertIsNotNone(backup.NAME.fullmatch(name))
        path = self.state / 'backups' / name
        with private.open_folder(str(path), private=True) as folder:
            raw = files.read(folder, 'manifest.json')
        self.assertEqual(hashlib.sha256(raw).hexdigest(), previous['details']['manifest_sha256'])
        return path

    def prepare(self, started, previous):
        self.assertIsNone(previous)
        self.assertNotIn('state', self.folder.names())
        self.folder.mkdir('state')
        for relative in ('attachments', layout.OBJECTS_PATH, layout.MANAGED):
            private.make_private_folder(str(self.state / relative))
        for relative in (storage.HOST_LOCK, layout.ATTACHMENT_LOCK):
            fixture_write(self.state / relative, b'')
        fixture_database(self.state / storage.HOST_DATABASE)
        fixture_database(self.state / layout.ATTACHMENT_DATABASE)
        for name in (layout.REGISTRY, layout.REGISTRY_LOCK, layout.REGISTRY_EXPECTED):
            fixture_write(self.state / layout.MANAGED / name, payload(name))
        for index in range(4096):
            run = self.state / layout.MANAGED / run_name(index)
            private.make_private_folder(str(run))
            for name in sorted(layout.RUN_FILES):
                fixture_write(run / name, payload(name))
            with private.open_folder(str(run), private=True, writable=True) as held:
                held.sync()
            if (index+1) % 512 == 0:
                phase('prepare_progress', started, runs=index+1, managed_entries=(index+1)*8+4)
        # All fixture entries persist across normal child exit; no finalizer owns them.
        for relative in (layout.OBJECTS_PATH, 'attachments', layout.MANAGED, ''):
            with private.open_folder(str(self.state / relative), private=True, writable=True) as held:
                held.sync()
        phase('prepared', started, runs=4096, managed_entries=32772)
        return dict(state_identity=self.state_identity(), runs=4096, managed_entries=32772)

    def make(self, started, previous):
        self.assertEqual(previous['details']['managed_entries'], 32772)
        original_copy, copy_count = files.copy, 0
        def copy_file(fd, folder, name):
            nonlocal copy_count
            result = original_copy(fd, folder, name)
            copy_count += 1
            if copy_count == 1 or copy_count % 4096 == 0:
                phase('first_copy' if copy_count == 1 else 'copy_progress', started,
                      copied_files=copy_count)
            return result
        operation_started = time.monotonic()
        with patch.object(files, 'copy', copy_file):
            path = Path(backup.make_backup(self.state))
        backup_seconds = time.monotonic()-operation_started
        self.assertEqual(path.parent, self.state / 'backups')
        manifest = backup.read_manifest(path)
        self.assertEqual(copy_count, len(manifest['files']))
        self.assertEqual(manifest['version'], 2)
        with private.open_folder(str(path), private=True) as folder:
            raw = files.read(folder, 'manifest.json')
        phase('make_done', started, copied_files=copy_count)
        return dict(state_identity=self.state_identity(), backup_name=path.name,
                    manifest_sha256=hashlib.sha256(raw).hexdigest(), copied_files=copy_count,
                    backup_seconds=backup_seconds)

    def verify(self, started, previous):
        path = self.backup_path(previous)
        manifest = backup.verify_backup(path)
        self.assertEqual(manifest['version'], 2)
        managed_files = {name: entry for name, entry in manifest['files'].items()
                         if name.startswith(layout.MANAGED+'/')}
        managed_directories = {name for name in manifest['directories']
                               if name == layout.MANAGED or name.startswith(layout.MANAGED+'/')}
        expected = {layout.MANAGED+'/'+name: payload(name) for name in
                    (layout.REGISTRY, layout.REGISTRY_LOCK, layout.REGISTRY_EXPECTED)}
        for index in range(4096):
            expected.update({layout.MANAGED+'/'+run_name(index)+'/'+name: payload(name)
                             for name in layout.RUN_FILES})
        self.assertEqual(set(managed_files), set(expected))
        self.assertEqual(managed_directories, {layout.MANAGED} |
                         {layout.MANAGED+'/'+run_name(index) for index in range(4096)})
        self.assertEqual(len(managed_files)+len(managed_directories), 32772)
        self.assertEqual(manifest['skipped'], [])
        for name, raw in expected.items():
            self.assertEqual((managed_files[name]['size'], managed_files[name]['sha256']),
                             (len(raw), hashlib.sha256(raw).hexdigest()))
        phase('verify_done', started, files=len(managed_files), directories=len(managed_directories))
        return dict(state_identity=self.state_identity(), backup_name=path.name,
                    manifest_sha256=previous['details']['manifest_sha256'], managed_entries=32772)

    def onepast(self, started, previous):
        self.assertEqual(previous['details']['managed_entries'], 32772)
        path = self.backup_path(previous)
        before = set(path.parent.iterdir())
        with private.open_folder(str(path), private=True, listing=True) as archive:
            with ExitStack() as observed:
                archive_before, _ = files.inventory(archive, observed)
            manifest_before = hashlib.sha256(files.read(archive, 'manifest.json')).hexdigest()
            self.assertEqual(manifest_before, previous['details']['manifest_sha256'])
            extra = self.state / layout.MANAGED / run_name(4096)
            private.make_private_folder(str(extra))
            with private.open_folder(str(extra.parent), private=True, writable=True) as held:
                held.sync()
            with self.assertRaises(backup.BackupError) as caught:
                backup.make_backup(self.state)
            self.assertEqual(caught.exception.kind, 'stray')
            self.assertEqual(caught.exception.details['paths'], (layout.MANAGED,))
            self.assertEqual(private.path_identity(str(path)), archive.identity()[:2])
            with ExitStack() as observed:
                archive_after, _ = files.inventory(archive, observed)
            self.assertEqual(archive_after, archive_before)
            self.assertEqual(hashlib.sha256(files.read(archive, 'manifest.json')).hexdigest(), manifest_before)
        self.assertEqual(set(path.parent.iterdir()), before)
        self.assertEqual([entry['name'] for entry in backup.list_backups(path.parent)], [path.name])
        phase('onepast_done', started, runs=4097, refused_managed_entries=32773)
        return dict(state_identity=self.state_identity(), backup_name=path.name,
                    manifest_sha256=previous['details']['manifest_sha256'], refused_entries=32773)
