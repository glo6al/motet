"""Explicit maximum-shape backup proof; ordinary discovery never builds it."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import time
import unittest
from unittest.mock import patch

from duplum import backup, backup_files as files, backup_layout as layout, private_storage as private

_fixtures = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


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


@unittest.skipUnless(os.environ.get('DUPLUM_BACKUP_FULL_MANAGED') == '1',
                     'Explicit 4,096-run maximum-shape proof only')
class ManagedLimitTests(unittest.TestCase):
    def test_maximum_managed_inventory_copies_verifies_and_refuses_one_extra(self):
        with DescriptorBudget() as budget:
            self.prove_maximum(budget)

    def prove_maximum(self, budget):
        started = time.monotonic()
        phase('setup_begin', started)
        fixture = _fixtures['CohortTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root = fixture.root
        fixture.mkdir(root / layout.MANAGED)
        payloads = {name: b'' if name in ('run.lock', layout.REGISTRY_LOCK) else
                    ('fictional ' + name).encode('ascii') for name in
                    layout.RUN_FILES | {layout.REGISTRY, layout.REGISTRY_LOCK, layout.REGISTRY_EXPECTED}}
        expected = {}
        for name in (layout.REGISTRY, layout.REGISTRY_LOCK, layout.REGISTRY_EXPECTED):
            relative = layout.MANAGED + '/' + name
            fixture.write(root / relative, payloads[name])
            expected[relative] = payloads[name]
        for index in range(4096):
            relative = layout.MANAGED + '/' + run_name(index)
            fixture.mkdir(root / relative)
            for name in sorted(layout.RUN_FILES):
                fixture.write(root / relative / name, payloads[name])
                expected[relative + '/' + name] = payloads[name]
        prepared = time.monotonic()
        phase('prepared', started, runs=4096, managed_entries=32772)
        original_copy, copy_count = files.copy, 0
        def copy_file(fd, folder, name):
            nonlocal copy_count
            result = original_copy(fd, folder, name)
            copy_count += 1
            if copy_count == 1 or copy_count % 4096 == 0:
                phase('first_copy' if copy_count == 1 else 'copy_progress', started,
                      copied_files=copy_count)
            return result
        phase('make_begin', started)
        with patch.object(files, 'copy', copy_file):
            path = Path(backup.make_backup(root))
        copied = time.monotonic()
        phase('make_done', started, copied_files=copy_count)
        manifest = backup.verify_backup(path)
        verified = time.monotonic()
        phase('verify_done', started, files=len(manifest['files']), directories=len(manifest['directories']))
        self.assertEqual(copy_count, len(manifest['files']))
        self.assertEqual(manifest['version'], 2)
        managed_files = {name: entry for name, entry in manifest['files'].items()
                         if name.startswith(layout.MANAGED + '/')}
        managed_directories = {name for name in manifest['directories']
                               if name == layout.MANAGED or name.startswith(layout.MANAGED + '/')}
        self.assertEqual(set(managed_files), set(expected))
        self.assertEqual(managed_directories, {layout.MANAGED} |
                         {layout.MANAGED + '/' + run_name(index) for index in range(4096)})
        self.assertEqual(len(managed_files) + len(managed_directories), 32772)
        self.assertEqual(len(managed_files) + len(managed_directories), layout.MAX_MANAGED_INVENTORY)
        self.assertEqual(manifest['skipped'], [])
        for name, raw in expected.items():
            self.assertEqual((managed_files[name]['size'], managed_files[name]['sha256']),
                             (len(raw), hashlib.sha256(raw).hexdigest()))
        before = set(path.parent.iterdir())
        fixture.mkdir(root / layout.MANAGED / run_name(4096))
        with self.assertRaises(backup.BackupError) as caught:
            backup.make_backup(root)
        self.assertEqual(caught.exception.kind, 'stray')
        self.assertEqual(set(path.parent.iterdir()), before)
        self.assertEqual([entry['name'] for entry in backup.list_backups(path.parent)], [path.name])
        phase('one_past_done', started, runs=4097, refused_managed_entries=32773)
        self.assertLess(budget.metrics.get('descriptor_peak', budget.metrics.get('descriptor_bound')), 64)
        print('MANAGED_LIMIT_METRICS ' + json.dumps(dict(entries=32772, runs=4096,
              files=len(managed_files), directories=len(managed_directories),
              prepare_seconds=prepared-started, make_seconds=copied-prepared,
              verify_seconds=verified-copied, total_seconds=time.monotonic()-started,
              peak_rss_bytes=peak_rss_bytes(), **budget.metrics), sort_keys=True), flush=True)
